"""Provider Router usage, dynamic window coupling, and token-to-quota calibration engine.

Zero third-party dependencies (Python stdlib only). Reads local ledgers read-only,
polls official CLIs (agy, hermes) in parallel, persists poll/calibration history in
a private SQLite DB, and never reads or emits secret credentials.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import http.client
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bifrost_bootstrap import parse_prometheus_metrics

DEFAULT_LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
DEFAULT_TEAMMATES_DB = DEFAULT_LOCALAPPDATA / "hermes" / "plugin-data" / "hermes-teammates" / "data.db"


def resolve_data_dir(data_dir: Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    override = os.environ.get("PROVIDER_ROUTER_DATA_DIR")
    return Path(override) if override else DEFAULT_LOCALAPPDATA / "ProviderRouter"


DEFAULT_DATA_DIR = resolve_data_dir()
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "usage-watch.sqlite3"
DEFAULT_HISTORY_DB = DEFAULT_DATA_DIR / "history.sqlite3"
DEFAULT_FREEPOOL_DIR = DEFAULT_DATA_DIR / "FreePool"
DEFAULT_CODEX_DIR = Path.home() / ".codex" / "sessions"
def discover_hermes_dbs() -> list[tuple[str, Path]]:
    """Discover default + all profile Hermes state.db files dynamically."""
    hermes_dir = DEFAULT_LOCALAPPDATA / "hermes"
    profiles = sorted((hermes_dir / "profiles").glob("*/state.db"))
    return [("default", hermes_dir / "state.db")] + [(p.parent.name, p) for p in profiles]


DEFAULT_HERMES_DBS = discover_hermes_dbs()
DEFAULT_LOCAL_HOSTS_CONFIG = Path(
    os.environ.get("PROVIDER_ROUTER_LOCAL_HOSTS_CONFIG", str(DEFAULT_DATA_DIR / "local-hosts.json"))
)

# Standard billing-equivalent weights (1.0x uncached in, 0.10x cache read, 1.25x cache write, 6.0x out)
EQ_W_IN = 1.0
EQ_W_CACHE_READ = 0.10
EQ_W_CACHE_WRITE = 1.25
EQ_W_OUT = 6.0
WEEKS_PER_MONTH = 30.4375 / 7.0  # ~4.3482 weeks/month for subdividing monthly pools to weekly


def weighted_equiv_tokens(inp: int, out: int, cache_read: int = 0, cache_write: int = 0) -> float:
    return (
        EQ_W_IN * max(0, int(inp or 0))
        + EQ_W_CACHE_READ * max(0, int(cache_read or 0))
        + EQ_W_CACHE_WRITE * max(0, int(cache_write or 0))
        + EQ_W_OUT * max(0, int(out or 0))
    )

# Documented free-tier reference notes & endpoint nature (clearly tagged as doc_limit vs live vs obs)
FREEPOOL_META: dict[str, dict[str, Any]] = {
    "openrouter": {
        "label": "OpenRouter (:free)",
        "url": "https://openrouter.ai/api/v1",
        "meter_kind": "daily_requests_congestion",
        "daily_req_cap": 1000,
        "doc_limit": "$10+ funded account: 1,000 :free req/day (50/day free tier); $0 key cap; shared congestion & quantization",
    },
    "groq": {
        "label": "Groq Free Tier",
        "url": "https://api.groq.com/openai/v1",
        "meter_kind": "per_model_rpd_tpd",
        "daily_req_cap": 1000,
        "doc_limit": "~1k RPD / 30 RPM / 200k-500k TPD per model",
    },
    "google": {
        "label": "Google AI Studio",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "meter_kind": "per_model_rpd",
        "daily_req_cap": 250,
        "doc_limit": "per-model free RPD/RPM (separate from Antigravity)",
    },
    "nvidia": {
        "label": "NVIDIA NIM",
        "url": "https://integrate.api.nvidia.com/v1",
        "meter_kind": "infinite_congestion",
        "daily_req_cap": None,
        "doc_limit": "infinite daily (40 RPM cap; queue/congestion-bound)",
    },
    "modelscope": {
        "label": "ModelScope",
        "url": "https://api-inference.modelscope.cn/v1",
        "meter_kind": "daily_req_gated",
        "daily_req_cap": 2000,
        "doc_limit": "2,000 req/day (region/identity verification gate may apply)",
    },
    "zai": {
        "label": "Z.AI (GLM)",
        "url": "https://api.z.ai/api/paas/v4",
        "meter_kind": "concurrency_rpm",
        "daily_req_cap": None,
        "doc_limit": "Free Flash tier: glm-4.7-flash & glm-4.5-flash (1 concurrent req; glm-5.3-flash is paid)",
    },
    "longcat": {
        "label": "LongCat",
        "url": "https://api.longcat.chat/openai/v1",
        "meter_kind": "daily_tokens",
        "daily_req_cap": None,
        "doc_limit": "Daily free token quota (eligible accounts; 00:00 daily reset)",
    },
    "cloudflare": {
        "label": "Cloudflare Workers AI",
        "url": "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
        "meter_kind": "daily_neurons",
        "daily_req_cap": 10000,
        "doc_limit": "10,000 neurons/day free (account_id required)",
    },
    "kilo": {
        "label": "Kilo Code Gateway",
        "url": "https://api.kilo.ai/api/gateway",
        "meter_kind": "keyless_congestion",
        "daily_req_cap": None,
        "keyless": True,
        "doc_limit": "Keyless free lane (:free IDs + kilo-auto/free; shared pool)",
    },
    "ovh": {
        "label": "OVHcloud AI Endpoints",
        "url": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
        "meter_kind": "keyless_congestion",
        "daily_req_cap": None,
        "keyless": True,
        "doc_limit": "EU keyless anonymous free lane (rate-limited; never add billing key)",
    },
    "blockrun": {
        "label": "BlockRun (free)",
        "url": "https://blockrun.ai/api/v1",
        "meter_kind": "keyless_congestion",
        "daily_req_cap": None,
        "keyless": True,
        "doc_limit": "Keyless free models (IP rate-limited; response names actual model)",
    },
    "vlmrun": {
        "label": "VLM Run Gateway",
        "url": "https://gateway.vlm.run/v1/openai",
        "meter_kind": "keyless_congestion",
        "daily_req_cap": None,
        "keyless": True,
        "doc_limit": "Keyless chat lane (qwen/qwen3.5-0.8b; no tool support)",
    },
    "cohere": {
        "label": "Cohere (Trial)",
        "url": "https://api.cohere.com/compatibility/v1",
        "meter_kind": "monthly_calls",
        "daily_req_cap": None,
        "monthly_req_cap": 1000,
        "doc_limit": "Trial key: 1,000 calls/mo, 20 RPM (north-mini-code-1.0 free on all keys)",
    },
    "requesty": {
        "label": "Requesty (free)",
        "url": "https://router.requesty.ai/v1",
        "meter_kind": "concurrency_rpm",
        "daily_req_cap": None,
        "doc_limit": "No-card free lane (gemma-4-31b, nemotron-3-ultra/omni/lightning)",
    },
    "aihubmix": {
        "label": "AIHubMix (-free)",
        "url": "https://aihubmix.com/v1",
        "meter_kind": "concurrency_rpm",
        "daily_req_cap": None,
        "doc_limit": "No-card free lane (-free IDs only, 10 RPM; public/synthetic only)",
    },
    "freeinference": {
        "label": "FreeInference (Harvard)",
        "url": "https://freeinference.org/v1",
        "meter_kind": "concurrency_rpm",
        "daily_req_cap": None,
        "doc_limit": "Harvard SEAS MadSys Lab free API (glm-5.3-flash, deepseek-v4-flash, qwen3.6-35b)",
    },
}

WINDOW_ORDER = {"5h": 1, "daily": 2, "weekly": 3, "monthly": 4}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def parse_dt(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(float(val), tz=timezone.utc)
        except (OSError, ValueError, OverflowError):
            return None
    s = str(val).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def norm_window(label: str | None) -> str:
    s = (label or "").strip().lower()
    if re.match(r"^(session|5h|5-hour|five hour)", s):
        return "5h"
    if re.match(r"^(daily|1d|24h)", s):
        return "daily"
    if re.match(r"^(weekly|7d|week)", s):
        return "weekly"
    if re.match(r"^(monthly|month)", s):
        return "monthly"
    return s or "window"


def model_family(model: str | None, pool: str) -> str:
    m = (model or "").strip().lower()
    if not m:
        return "pool-avg"
    if "opus" in m:
        return "claude-opus-5-5"
    if "sonnet" in m:
        return "claude-sonnet-5-5"
    if "fable" in m:
        return "claude-fable-5-2"
    if "neon" in m:
        return "gemini-4-neon"
    if "carbon" in m:
        return "gemini-4-carbon"
    if "helium" in m:
        return "gemini-helium"
    if "hydrogen" in m:
        return "gemini-4-hydrogen"
    if "astra" in m:
        return "gpt-6.3-astra"
    if "luna" in m:
        return "gpt-6-luna"
    return m


def parse_retry_after(reason: str | None, now: datetime) -> datetime | None:
    if not reason:
        return None
    m_dt = re.search(r"\((\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", reason)
    if m_dt:
        try:
            local_tz = datetime.now().astimezone().tzinfo
            dt = datetime.strptime(m_dt.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=local_tz)
            dt_utc = dt.astimezone(timezone.utc)
            if dt_utc > now:
                return dt_utc + timedelta(seconds=30)
        except ValueError:
            pass
    mins = 0
    mh = re.search(r"(\d+)\s*h", reason)
    mm = re.search(r"(\d+)\s*m", reason)
    ms = re.search(r"(\d+)\s*s", reason)
    if mh:
        mins += int(mh.group(1)) * 60
    if mm:
        mins += int(mm.group(1))
    if mins > 0:
        return now + timedelta(minutes=mins, seconds=30)
    if ms:
        return now + timedelta(seconds=int(ms.group(1)) + 15)
    return now + timedelta(minutes=15)


# ---------------------------------------------------------------------------
# SQLite storage
# ---------------------------------------------------------------------------
def open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS poll_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc TEXT NOT NULL,
            provider TEXT NOT NULL,
            pool TEXT NOT NULL,
            window TEXT NOT NULL,
            remaining_pct REAL NOT NULL,
            reset_utc TEXT,
            source TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_poll_pool_win_ts
            ON poll_snapshots(pool, window, ts_utc);

        CREATE TABLE IF NOT EXISTS coupling_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_key TEXT NOT NULL UNIQUE,
            ts_utc TEXT NOT NULL,
            pool TEXT NOT NULL,
            delta_5h REAL NOT NULL,
            delta_wk REAL NOT NULL,
            source TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS token_cal_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_key TEXT NOT NULL UNIQUE,
            ts_utc TEXT NOT NULL,
            pool TEXT NOT NULL,
            model_hint TEXT NOT NULL,
            window TEXT NOT NULL,
            delta_pct REAL NOT NULL,
            input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            cache_read_tokens INTEGER NOT NULL,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            reasoning_tokens INTEGER NOT NULL,
            total_tokens INTEGER NOT NULL,
            source TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS token_watermarks (
            source_key TEXT PRIMARY KEY,
            ts_utc TEXT NOT NULL,
            pool TEXT NOT NULL,
            model_hint TEXT NOT NULL,
            window TEXT NOT NULL DEFAULT '',
            reset_utc TEXT,
            input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            cache_read_tokens INTEGER NOT NULL,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            reasoning_tokens INTEGER NOT NULL,
            total_tokens INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS external_burn_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc TEXT NOT NULL,
            pool TEXT NOT NULL,
            window TEXT NOT NULL,
            delta_pct REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ext_burn_pool_ts
            ON external_burn_events(pool, ts_utc);

        CREATE TABLE IF NOT EXISTS provider_cooldowns (
            provider TEXT PRIMARY KEY,
            retry_after_utc TEXT NOT NULL,
            note TEXT
        );

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    # Safe additive migrations for existing SQLite databases
    cal_cols = {r[1] for r in con.execute("PRAGMA table_info(token_cal_samples)").fetchall()}
    if "cache_write_tokens" not in cal_cols:
        con.execute("ALTER TABLE token_cal_samples ADD COLUMN cache_write_tokens INTEGER NOT NULL DEFAULT 0")
    wm_cols = {r[1] for r in con.execute("PRAGMA table_info(token_watermarks)").fetchall()}
    if "window" not in wm_cols:
        con.execute("ALTER TABLE token_watermarks ADD COLUMN window TEXT NOT NULL DEFAULT ''")
    if "reset_utc" not in wm_cols:
        con.execute("ALTER TABLE token_watermarks ADD COLUMN reset_utc TEXT")
    if "cache_write_tokens" not in wm_cols:
        con.execute("ALTER TABLE token_watermarks ADD COLUMN cache_write_tokens INTEGER NOT NULL DEFAULT 0")
    return con


# ---------------------------------------------------------------------------
# Idempotent historical calibration seeding (real observed data only)
# ---------------------------------------------------------------------------
def seed_from_history_db(con: sqlite3.Connection, history_db: Path) -> None:
    if not history_db.exists():
        return
    try:
        src = sqlite3.connect(f"file:{history_db}?mode=ro", uri=True)
        rows = src.execute(
            "SELECT id, opened_utc, spec, baseline, result, final_meter FROM assignments"
        ).fetchall()
        src.close()
    except sqlite3.Error:
        return

    # Accumulate across consecutive assignments within the same reset window so
    # below-resolution 0.00% rounding steps don't bias weekly tok/1% or 5h/wk ratio.
    acc_wk: dict[tuple[str, str, str], dict[str, Any]] = {}
    acc_cp: dict[tuple[str, str, str], dict[str, Any]] = {}

    for aid, opened_utc, sp_s, bl_s, rs_s, fm_s in rows:
        try:
            sp = json.loads(sp_s) if sp_s else {}
            bl = json.loads(bl_s) if bl_s else {}
            rs = json.loads(rs_s) if rs_s else {}
            fm = json.loads(fm_s) if fm_s else {}
        except ValueError:
            continue
        pool = sp.get("pool")
        if not pool:
            continue
        tot = int(rs.get("total_tokens") or 0)
        inp = int(rs.get("input_tokens") or 0)
        out = int(rs.get("output_tokens") or 0)
        cache = int(rs.get("cache_read_tokens") or 0)
        reas = int(rs.get("thinking_tokens") or rs.get("reasoning_tokens") or 0)
        if tot <= 0 and (inp + out) > 0:
            tot = inp + out
        if tot <= 0:
            continue
        fam = model_family(rs.get("actual") or sp.get("requested"), pool)
        ts = opened_utc or iso_utc(utc_now())

        d5 = None
        r5 = bl.get("5h_reset")
        if (
            bl.get("5h") is not None
            and fm.get("5h") is not None
            and r5 == fm.get("5h_reset")
        ):
            diff = float(bl["5h"]) - float(fm["5h"])
            if 0.001 < diff < 50.0:
                d5 = diff
                con.execute(
                    """
                    INSERT OR IGNORE INTO token_cal_samples
                    (source_key, ts_utc, pool, model_hint, window, delta_pct,
                     input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source)
                    VALUES (?, ?, ?, ?, '5h', ?, ?, ?, ?, ?, ?, 'history_sqlite')
                    """,
                    (f"hist:{aid}:5h", ts, pool, fam, d5, inp, out, cache, reas, tot),
                )

        rw = bl.get("weekly_reset")
        if (
            bl.get("weekly") is not None
            and fm.get("weekly") is not None
            and rw == fm.get("weekly_reset")
            and rw is not None
        ):
            dw_raw = float(bl["weekly"]) - float(fm["weekly"])
            if 0.0 <= dw_raw < 50.0:
                wkey = (pool, fam, str(rw))
                wbuf = acc_wk.setdefault(
                    wkey, {"inp": 0, "out": 0, "cache": 0, "reas": 0, "tot": 0, "dw": 0.0}
                )
                wbuf["inp"] += inp
                wbuf["out"] += out
                wbuf["cache"] += cache
                wbuf["reas"] += reas
                wbuf["tot"] += tot
                wbuf["dw"] += dw_raw
                if wbuf["dw"] > 0.001:
                    con.execute(
                        """
                        INSERT OR IGNORE INTO token_cal_samples
                        (source_key, ts_utc, pool, model_hint, window, delta_pct,
                         input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source)
                        VALUES (?, ?, ?, ?, 'weekly', ?, ?, ?, ?, ?, ?, 'history_sqlite')
                        """,
                        (
                            f"hist_acc:{aid}:weekly",
                            ts,
                            pool,
                            fam,
                            wbuf["dw"],
                            wbuf["inp"],
                            wbuf["out"],
                            wbuf["cache"],
                            wbuf["reas"],
                            wbuf["tot"],
                        ),
                    )
                    del acc_wk[wkey]

                if d5 is not None and r5 is not None:
                    ckey = (pool, str(r5), str(rw))
                    cbuf = acc_cp.setdefault(ckey, {"d5": 0.0, "dw": 0.0})
                    cbuf["d5"] += d5
                    cbuf["dw"] += dw_raw
                    if cbuf["dw"] > 0.001:
                        con.execute(
                            """
                            INSERT OR IGNORE INTO coupling_samples
                            (source_key, ts_utc, pool, delta_5h, delta_wk, source)
                            VALUES (?, ?, ?, ?, ?, 'history_sqlite')
                            """,
                            (f"hist_couple_acc:{aid}", ts, pool, cbuf["d5"], cbuf["dw"]),
                        )
                        del acc_cp[ckey]


def seed_from_claude_usage(con: sqlite3.Connection, claude_jsonl: Path) -> None:
    if not claude_jsonl.exists():
        return
    pool = "agy:Claude and GPT models"
    try:
        items = [json.loads(line) for line in claude_jsonl.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    except (OSError, ValueError):
        return

    def extract_meter(obj: dict[str, Any]) -> tuple[float | None, float | None, str | None]:
        if "5h" in obj and "weekly" in obj:
            return float(obj["5h"]), float(obj["weekly"]), obj.get("at")
        buckets = obj.get("buckets")
        if isinstance(buckets, list):
            v5 = vw = None
            for b in buckets:
                if b.get("window") == "5h":
                    v5 = float(b.get("remaining_fraction", 0)) * 100.0
                elif b.get("window") == "weekly":
                    vw = float(b.get("remaining_fraction", 0)) * 100.0
            return v5, vw, obj.get("at")
        return None, None, None

    prev_meter: tuple[int, float, float, str | None] | None = None
    pending_call: tuple[int, dict[str, Any]] | None = None

    for idx, obj in enumerate(items):
        v5, vw, at = extract_meter(obj)
        if v5 is not None and vw is not None:
            if prev_meter is not None:
                p_idx, p5, pw, p_at = prev_meter
                d5 = p5 - v5
                dw = pw - vw
                ts = at or p_at or iso_utc(utc_now())
                if 0.005 < d5 < 50.0 and 0.005 < dw < 50.0:
                    con.execute(
                        """
                        INSERT OR IGNORE INTO coupling_samples
                        (source_key, ts_utc, pool, delta_5h, delta_wk, source)
                        VALUES (?, ?, ?, ?, ?, 'claude_usage_jsonl')
                        """,
                        (f"claude_couple:{p_idx}->{idx}", ts, pool, d5, dw),
                    )
                    if pending_call is not None:
                        c_idx, call_obj = pending_call
                        u = call_obj.get("usage") or {}
                        inp = int(u.get("input_tokens") or 0)
                        out = int(u.get("output_tokens") or 0)
                        cache = int(u.get("cache_read_tokens") or 0)
                        reas = int(u.get("thinking_tokens") or 0)
                        tot = int(u.get("total_tokens") or (inp + out))
                        fam = model_family(call_obj.get("requested") or call_obj.get("model"), pool)
                        if tot > 0:
                            for win, dp in (("5h", d5), ("weekly", dw)):
                                con.execute(
                                    """
                                    INSERT OR IGNORE INTO token_cal_samples
                                    (source_key, ts_utc, pool, model_hint, window, delta_pct,
                                     input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'claude_usage_jsonl')
                                    """,
                                    (f"claude_call:{c_idx}:{win}", ts, pool, fam, win, dp, inp, out, cache, reas, tot),
                                )
            prev_meter = (idx, v5, vw, at)
            pending_call = None
        elif obj.get("usage") and obj.get("phase") == "call":
            pending_call = (idx, obj)


def seed_from_astra_usage(con: sqlite3.Connection, astra_jsonl: Path) -> None:
    if not astra_jsonl.exists():
        return
    pool = "openai-codex"
    try:
        items = [json.loads(line) for line in astra_jsonl.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    except (OSError, ValueError):
        return
    prev = None
    for idx, obj in enumerate(items):
        wins = {norm_window(w.get("label")): w for w in (obj.get("windows") or []) if isinstance(w, dict)}
        w5, ww = wins.get("5h"), wins.get("weekly")
        if not w5 or not ww:
            continue
        cur = (
            idx,
            float(w5.get("used_percent", 0)),
            w5.get("resets_at"),
            float(ww.get("used_percent", 0)),
            ww.get("resets_at"),
            obj.get("fetched_at") or iso_utc(utc_now()),
        )
        if prev and cur[2] == prev[2] and cur[4] == prev[4]:
            d5 = cur[1] - prev[1]
            dw = cur[3] - prev[3]
            if d5 > 0.0 and dw > 0.0:
                con.execute(
                    """
                    INSERT OR IGNORE INTO coupling_samples
                    (source_key, ts_utc, pool, delta_5h, delta_wk, source)
                    VALUES (?, ?, ?, ?, ?, 'astra_usage_jsonl')
                    """,
                    (f"astra_couple:{prev[0]}->{cur[0]}", cur[5], pool, d5, dw),
                )
        prev = cur


def seed_from_codex_rollouts(con: sqlite3.Connection, codex_dir: Path, max_files: int = 8) -> None:
    if not codex_dir.exists():
        return
    pool = "openai-codex"
    files = sorted(
        codex_dir.rglob("rollout-*.jsonl"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True,
    )[:max_files]
    for fpath in files:
        fname = fpath.name
        # Track last tick anchors per window so integer-percent meters accumulate
        # ALL intermediate tokens between ticks (eliminating single-turn selection bias).
        anchor_5h = None
        anchor_wk = None
        anchor_cp = None
        try:
            with fpath.open("r", encoding="utf-8", errors="replace") as fh:
                for lno, line in enumerate(fh):
                    if '"token_count"' not in line or '"rate_limits":{' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    p = obj.get("payload") or {}
                    info = p.get("info") or {}
                    tot_u = info.get("total_token_usage") or {}
                    rl = p.get("rate_limits") or {}
                    pr, sec = rl.get("primary") or {}, rl.get("secondary") or {}
                    if not tot_u or pr.get("used_percent") is None or sec.get("used_percent") is None:
                        continue
                    inp = int(tot_u.get("input_tokens") or 0)
                    cache = int(tot_u.get("cached_input_tokens") or 0)
                    out = int(tot_u.get("output_tokens") or 0)
                    reas = int(tot_u.get("reasoning_output_tokens") or 0)
                    tot = int(tot_u.get("total_tokens") or (inp + out))
                    cur = (
                        lno,
                        obj.get("timestamp") or iso_utc(utc_now()),
                        inp,
                        cache,
                        out,
                        reas,
                        tot,
                        float(pr["used_percent"]),
                        pr.get("resets_at"),
                        float(sec["used_percent"]),
                        sec.get("resets_at"),
                    )

                    # 5h tick accumulator
                    if anchor_5h is None or cur[8] != anchor_5h[8] or cur[6] < anchor_5h[6] or cur[7] < anchor_5h[7]:
                        anchor_5h = cur
                    elif cur[7] > anchor_5h[7] and cur[6] > anchor_5h[6]:
                        d5 = cur[7] - anchor_5h[7]
                        if 0.0 < d5 < 50.0:
                            din = max(0, cur[2] - anchor_5h[2])
                            dcache = max(0, cur[3] - anchor_5h[3])
                            dout = max(0, cur[4] - anchor_5h[4])
                            dreas = max(0, cur[5] - anchor_5h[5])
                            dtot = max(0, cur[6] - anchor_5h[6])
                            uncached_in = max(0, din - dcache)
                            con.execute(
                                """
                                INSERT OR IGNORE INTO token_cal_samples
                                (source_key, ts_utc, pool, model_hint, window, delta_pct,
                                 input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source)
                                VALUES (?, ?, ?, 'codex-session', '5h', ?, ?, ?, ?, ?, ?, 'codex_rollout')
                                """,
                                (f"codex_acc:{fname}:{lno}:5h", cur[1], pool, d5, uncached_in, dout, dcache, dreas, dtot),
                            )
                        anchor_5h = cur

                    # Weekly tick accumulator
                    if anchor_wk is None or cur[10] != anchor_wk[10] or cur[6] < anchor_wk[6] or cur[9] < anchor_wk[9]:
                        anchor_wk = cur
                    elif cur[9] > anchor_wk[9] and cur[6] > anchor_wk[6]:
                        dw = cur[9] - anchor_wk[9]
                        if 0.0 < dw < 50.0:
                            din = max(0, cur[2] - anchor_wk[2])
                            dcache = max(0, cur[3] - anchor_wk[3])
                            dout = max(0, cur[4] - anchor_wk[4])
                            dreas = max(0, cur[5] - anchor_wk[5])
                            dtot = max(0, cur[6] - anchor_wk[6])
                            uncached_in = max(0, din - dcache)
                            con.execute(
                                """
                                INSERT OR IGNORE INTO token_cal_samples
                                (source_key, ts_utc, pool, model_hint, window, delta_pct,
                                 input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source)
                                VALUES (?, ?, ?, 'codex-session', 'weekly', ?, ?, ?, ?, ?, ?, 'codex_rollout')
                                """,
                                (f"codex_acc:{fname}:{lno}:wk", cur[1], pool, dw, uncached_in, dout, dcache, dreas, dtot),
                            )
                        anchor_wk = cur

                    # Coupled 5h/wk accumulator (emits when weekly ticks inside same 5h + weekly windows)
                    if (
                        anchor_cp is None
                        or cur[8] != anchor_cp[8]
                        or cur[10] != anchor_cp[10]
                        or cur[7] < anchor_cp[7]
                        or cur[9] < anchor_cp[9]
                    ):
                        anchor_cp = cur
                    elif cur[9] > anchor_cp[9] and cur[7] > anchor_cp[7]:
                        d5c = cur[7] - anchor_cp[7]
                        dwc = cur[9] - anchor_cp[9]
                        if 0.0 < d5c < 80.0 and 0.0 < dwc < 50.0:
                            con.execute(
                                """
                                INSERT OR IGNORE INTO coupling_samples
                                (source_key, ts_utc, pool, delta_5h, delta_wk, source)
                                VALUES (?, ?, ?, ?, ?, 'codex_rollout')
                                """,
                                (f"codex_couple_acc:{fname}:{lno}", cur[1], pool, d5c, dwc),
                            )
                        anchor_cp = cur
        except OSError:
            continue


_RUN_FIELDS = """run_id teammate status provider model requested_route requested_effort
    kanban_outcome created_at completed_at api_calls duration_seconds tokens_input tokens_output
    tokens_cache_read tokens_cache_write tokens_reasoning tokens_total usage_source usage_issue""".split()
_CHANNELS = {"in": "input", "out": "output", "cache_read": "cache_read",
             "cache_write": "cache_write", "reasoning": "reasoning", "total": "total"}


def _run_rows(path):
    # Never select payloads, including when the plugin adds columns.
    if not path:
        return None
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
            if not columns:
                return None
            projection = ", ".join(k if k in columns else f"NULL AS {k}" for k in _RUN_FIELDS)
            db.row_factory = sqlite3.Row
            return db.execute(f"SELECT {projection} FROM runs ORDER BY created_at DESC").fetchall()
    except (sqlite3.Error, OSError):
        return None


def _route(row):
    route = str(row["requested_route"] or row["provider"] or "unknown")
    labels = (route.lower(), str(row["provider"]).lower())
    for tier in ("local", "free"):
        if any(label.startswith((tier, "bifrost-" + tier)) for label in labels):
            return route, tier
    return route, "paid"


def read_teammates_summary(teammates_db: Path | None, *, now: datetime | None = None) -> dict[str, Any]:
    return _summary_contract(read_teammates_db(teammates_db, now=now))


def _summary_contract(summary):
    totals = summary['totals']
    totals['tokens_in'] = totals.pop('tokens_input')
    totals['tokens_out'] = totals.pop('tokens_output')
    totals.pop('runs')
    totals.pop('usage_issues')
    for row in summary['recent']:
        row.pop('kanban_outcome', None)
    for row in summary['by_teammate']:
        for key in ('tokens_input', 'tokens_output', 'tokens_cache_read', 'last_status', 'last_utc'):
            row.pop(key, None)
    return {k: summary[k] for k in ('available', 'db_path', 'totals', 'active_runs', 'recent', 'by_model', 'by_teammate')}


def read_teammates_db(teammates_db: Path | None, *, now: datetime | None = None) -> dict[str, Any]:
    return _run_summary(teammates_db, _run_rows(teammates_db), now or utc_now())


def _timing(row):
    start, end = parse_dt(row['created_at']), parse_dt(row['completed_at'])
    duration = _safe_float(row['duration_seconds'])
    if not duration or duration < 0:
        duration = (end - start).total_seconds() if start and end and end > start else None
    return start, duration


def _run_summary(path, rows, now):
    counts = dict.fromkeys(("running", "succeeded", "failed", "other"), 0)
    totals = dict(counts, total=0, runs=0, usage_issues=0, **dict.fromkeys(("tokens_" + k for k in _CHANNELS.values()), 0))
    models, teammates = {}, {}
    active, recent = [], []
    for row in rows or ():
        route, tier = _route(row)
        provider, model, teammate = (row[k] or "unknown" for k in ("provider", "model", "teammate"))
        status = row["status"]
        state = status if status in counts else "other"
        started, duration = _timing(row)
        info = dict(run_id=str(row["run_id"] or ""), teammate=teammate, provider=provider, model=model,
                    route=route, effort=row["requested_effort"], created_utc=iso_utc(started))
        if state == "running":
            active.append(dict(info, elapsed_s=max(0.0, (now - started).total_seconds()) if started is not None else None))
        tokens = {"tokens_" + v: _safe_int(row["tokens_" + v]) for v in _CHANNELS.values()}
        if len(recent) < 10:
            recent.append(dict(info, status=status, kanban_outcome=row["kanban_outcome"], outcome=row["kanban_outcome"], duration_s=duration,
                               tokens_total=tokens["tokens_total"] if row["tokens_total"] is not None else None, usage_source=row["usage_source"],
                               usage_issue=row["usage_issue"]))
        totals["total"] += 1
        totals["runs"] += 1
        totals["usage_issues"] += bool(row["usage_issue"])
        totals[state] += 1
        group = models.setdefault((route, provider, model), dict(counts, route=route, provider=provider,
            model=model, tier=tier, runs=0, teammates=set(), seconds=0.0, timed=0,
            tokens_total=0, tokens_in=0, tokens_out=0, tokens_cache_read=0))
        group["teammates"].add(teammate)
        person = teammates.setdefault(teammate, dict(teammate=teammate, route=route, model=model,
            runs=0, running=0, succeeded=0, failed=0, tokens_total=0, seconds=0.0, timed=0,
            tokens_input=0, tokens_output=0, tokens_cache_read=0, last_status=status, last_utc=info["created_utc"]))
        for k, value in tokens.items():
            totals[k] += value
            if k in group:
                group[k] += value
            if k in person:
                person[k] += value
        group["tokens_in"] += tokens["tokens_input"]
        group["tokens_out"] += tokens["tokens_output"]
        for item in (group, person):
            item["runs"] += 1
            if state in item:
                item[state] += 1
            if duration is not None:
                item["timed"] += 1
                item["seconds"] += duration
    for groups in (models, teammates):
        for item in groups.values():
            n, seconds = item.pop("timed"), item.pop("seconds")
            item["avg_duration_s"] = seconds / n if n else None
    for group in models.values():
        decided = group["succeeded"] + group["failed"]
        group["success_rate"] = round(100.0 * group["succeeded"] / decided, 1) if decided else None
        group["teammates"] = sorted(group["teammates"])
    return dict(available=rows is not None, db_path=str(path) if path else "", totals=totals,
                active_runs=active, recent=recent, recent_runs=recent,
                by_role=sorted(teammates.values(), key=lambda g: (-g["runs"], g["teammate"])),
                by_model=sorted(models.values(), key=lambda g: (-g["running"], -g["runs"], g["route"], g["model"])),
                by_teammate=sorted(teammates.values(), key=lambda g: (-g["running"], -g["runs"], g["teammate"])))


def read_teammates_token_totals(teammates_db: Path | None) -> dict[tuple[str, str], dict[str, int]]:
    return _agy_totals(_run_rows(teammates_db))


def _agy_totals(rows):
    totals = {}
    for row in rows or ():
        if (row["provider"] != "agy-acp" or row["status"] not in ("succeeded", "failed", "completed")
                or row["usage_source"] != "final" or row["usage_issue"] is not None
                or _safe_int(row["tokens_total"]) <= 0):
            continue
        model = str(row["model"]).lower()
        if "claude" in model or "gpt" in model:
            pool = "agy:Claude and GPT models"
        elif "gemini" in model:
            pool = "agy:Gemini Models"
        else:
            continue
        acc = totals.setdefault((pool, model_family(model, pool)), {})
        for channel in _CHANNELS.values():
            key = channel + "_tokens"
            acc[key] = acc.get(key, 0) + _safe_int(row["tokens_" + channel])
    return totals


def read_hermes_token_totals(hermes_dbs: list[tuple[str, Path]]) -> dict[tuple[str, str], dict[str, int]]:
    """Sum token usage across Hermes profiles grouped by (pool, model_family)."""
    totals: dict[tuple[str, str], dict[str, int]] = {}
    provider_to_pool = {
        "google-ai-ultra": "google-ai-ultra",
        "openai-codex": "openai-codex",
        "anthropic": "anthropic",
    }
    for _label, dbp in hermes_dbs:
        if not dbp.exists():
            continue
        try:
            src = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
            cols = {r[1] for r in src.execute("PRAGMA table_info(session_model_usage)").fetchall()}
            cw_expr = "SUM(COALESCE(cache_write_tokens, 0))" if "cache_write_tokens" in cols else "0"
            rows = src.execute(
                f"""
                SELECT billing_provider, model,
                       SUM(COALESCE(input_tokens, 0)),
                       SUM(COALESCE(output_tokens, 0)),
                       SUM(COALESCE(cache_read_tokens, 0)),
                       {cw_expr},
                       SUM(COALESCE(reasoning_tokens, 0))
                FROM session_model_usage
                WHERE billing_provider IN ('google-ai-ultra', 'openai-codex', 'anthropic')
                GROUP BY billing_provider, model
                """
            ).fetchall()
            src.close()
        except sqlite3.Error:
            continue
        for prov, mod, inp, out, cache, cwrite, reas in rows:
            pool = provider_to_pool.get(prov)
            if not pool:
                continue
            fam = model_family(mod, pool)
            key = (pool, fam)
            acc = totals.setdefault(
                key,
                {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "reasoning_tokens": 0,
                    "total_tokens": 0,
                },
            )
            acc["input_tokens"] += int(inp or 0)
            acc["output_tokens"] += int(out or 0)
            acc["cache_read_tokens"] += int(cache or 0)
            acc["cache_write_tokens"] += int(cwrite or 0)
            acc["reasoning_tokens"] += int(reas or 0)
            acc["total_tokens"] += int(inp or 0) + int(out or 0) + int(cache or 0) + int(cwrite or 0)
    return totals


# ---------------------------------------------------------------------------
# Live CLI / endpoint polling
# ---------------------------------------------------------------------------
def resolve_exe(name: str, fallbacks: list[str]) -> str | None:
    hit = shutil.which(name)
    if hit:
        return hit
    for pat in fallbacks:
        matches = sorted(glob.glob(pat), key=lambda p: os.path.getmtime(p), reverse=True)
        if matches:
            return matches[0]
    return None


def run_cli_json(cmd: list[str], timeout_s: int = 20) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_s,
            encoding="utf-8",
            errors="replace",
        )
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return -2, "", f"timed out after {timeout_s}s"
    except OSError as exc:
        return -1, "", str(exc)


def poll_agy(agy_exe: str | None, now: datetime) -> dict[str, Any]:
    t0 = time.perf_counter()
    if not agy_exe:
        return {"provider": "agy", "source": "live", "pools": [], "error": "agy executable not found", "note": None, "retry_after": None, "elapsed_ms": 0}
    rc, out, err = run_cli_json([agy_exe, "usage", "--json"])
    ms = int((time.perf_counter() - t0) * 1000)
    try:
        data = json.loads(out)
        groups = data["command"]["data"]["groups"]
    except Exception:
        return {"provider": "agy", "source": "live", "pools": [], "error": (err.strip() or f"agy exited {rc}"), "note": None, "retry_after": None, "elapsed_ms": ms}

    pools = []
    for g in groups:
        gname = str(g.get("name") or "")
        desc = str(g.get("description") or "")
        models_sub = ""
        m = re.search(r"Models within this group:\s*(.+)$", desc)
        if m:
            parts = [re.sub(r"^(Gemini|Claude)\s+", "", s.strip()) for s in m.group(1).split(",")]
            models_sub = ", ".join(p for p in parts if p)
        buckets = []
        for b in g.get("buckets") or []:
            win = norm_window(b.get("window"))
            frac = float(b.get("remaining_fraction", 0.0))
            rem = max(0.0, min(100.0, frac * 100.0))
            reset_dt = parse_dt(b.get("reset_time"))
            stale = (reset_dt is not None) and (reset_dt < now)
            buckets.append(
                {
                    "window": win,
                    "remaining_pct": round(rem, 4),
                    "reset_utc": iso_utc(reset_dt),
                    "asof_utc": iso_utc(now),
                    "stale": stale,
                }
            )
        buckets.sort(key=lambda x: (WINDOW_ORDER.get(x["window"], 9), x["window"]))
        pools.append(
            {
                "pool": f"agy:{gname}",
                "title": gname,
                "provider": "agy",
                "subtitle": models_sub,
                "source": "live",
                "buckets": buckets,
                "note": None,
                "error": None,
            }
        )
    return {"provider": "agy", "source": "live", "pools": pools, "error": None, "note": None, "retry_after": None, "elapsed_ms": ms}


def poll_hermes_provider(
    hermes_exe: str | None,
    provider_key: str,
    hermes_slug: str,
    pool_id: str,
    default_title: str,
    now: datetime,
    codex_dir: Path | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    res_err = None
    unavail = None
    retry_after = None
    unconfigured = False
    buckets: list[dict[str, Any]] = []
    title = default_title
    source = "live"

    if hermes_exe:
        rc, out, err = run_cli_json([hermes_exe, "usage", "--provider", hermes_slug, "--json"])
        combined = f"{out}\n{err}".strip()
        if "no credential is configured" in combined.lower():
            unconfigured = True
        else:
            try:
                data = json.loads(out)
                unavail = data.get("unavailable_reason")
                wins = data.get("windows") or []
                plan = data.get("plan")
                if plan:
                    title = f"{default_title} ({plan})"
                asof_dt = parse_dt(data.get("fetched_at")) or now
                for w in wins:
                    win = norm_window(w.get("label"))
                    used = float(w.get("used_percent", 0.0))
                    rem = max(0.0, min(100.0, 100.0 - used))
                    reset_dt = parse_dt(w.get("resets_at"))
                    stale = (reset_dt is not None) and (reset_dt < now)
                    buckets.append(
                        {
                            "window": win,
                            "remaining_pct": round(rem, 4),
                            "reset_utc": iso_utc(reset_dt),
                            "asof_utc": iso_utc(asof_dt),
                            "stale": stale,
                        }
                    )
                buckets.sort(key=lambda x: (WINDOW_ORDER.get(x["window"], 9), x["window"]))
                if not buckets and unavail:
                    if re.search(r"rate[\s-]*limit|retry[\s-]*after|cooldown", unavail, re.I):
                        source = "cooldown"
                        retry_after = parse_retry_after(unavail, now)
                    else:
                        source = "unavailable"
                        res_err = "usage_unavailable"
            except Exception:
                res_err = err.strip() or out.strip() or f"hermes usage exited {rc}"
    else:
        unconfigured = provider_key not in ("codex",)

    # Automatic fallback for Codex to local rollout logs if live API unavailable
    if provider_key == "codex" and not buckets and codex_dir and codex_dir.exists():
        fb = read_codex_rollout_latest(codex_dir, now)
        if fb:
            title, buckets = fb
            source = "log"
            res_err = None
            unavail = None

    ms = int((time.perf_counter() - t0) * 1000)
    pool_entry = {
        "pool": pool_id,
        "title": title,
        "provider": provider_key,
        "subtitle": "",
        "source": source,
        "buckets": buckets,
        "note": unavail,
        "error": res_err,
        "unconfigured": unconfigured,
        "retry_after_utc": iso_utc(retry_after),
    }
    return {
        "provider": provider_key,
        "source": source,
        "pools": [] if unconfigured else [pool_entry],
        "error": res_err,
        "note": unavail,
        "retry_after": iso_utc(retry_after),
        "unconfigured": unconfigured,
        "elapsed_ms": ms,
    }


def read_codex_rollout_latest(codex_dir: Path, now: datetime) -> tuple[str, list[dict[str, Any]]] | None:
    files = sorted(
        codex_dir.rglob("rollout-*.jsonl"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
        reverse=True,
    )[:6]
    for fpath in files:
        try:
            lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits":{' not in line:
                continue
            try:
                obj = json.loads(line)
                rl = (obj.get("payload") or {}).get("rate_limits")
                if not rl:
                    continue
                asof = parse_dt(obj.get("timestamp")) or now
                plan = rl.get("plan_type")
                title = f"Codex ({plan})" if plan else "Codex"
                buckets = []
                for k in ("primary", "secondary"):
                    w = rl.get(k)
                    if not w:
                        continue
                    reset_dt = parse_dt(w.get("resets_at"))
                    wmin = int(w.get("window_minutes") or 0)
                    win = "5h" if wmin == 300 else ("weekly" if wmin == 10080 else f"{wmin}m")
                    stale = (reset_dt is not None) and (reset_dt < now)
                    rem = 100.0 if stale else max(0.0, min(100.0, 100.0 - float(w.get("used_percent", 0.0))))
                    buckets.append(
                        {
                            "window": win,
                            "remaining_pct": round(rem, 4),
                            "reset_utc": iso_utc(reset_dt),
                            "asof_utc": iso_utc(asof),
                            "stale": stale,
                        }
                    )
                buckets.sort(key=lambda x: (WINDOW_ORDER.get(x["window"], 9), x["window"]))
                return title, buckets
            except ValueError:
                continue
    return None


# ---------------------------------------------------------------------------
# Dynamic window coupling + token calibration math
# ---------------------------------------------------------------------------
def cached_buckets(con: sqlite3.Connection, pool: str, now: datetime) -> list[dict[str, Any]]:
    # Check expiry after selecting the newest reading; never revive superseded windows.
    rows = con.execute("""
        SELECT window, remaining_pct, reset_utc, ts_utc FROM poll_snapshots
        WHERE id IN (SELECT MAX(id) FROM poll_snapshots WHERE pool = ? GROUP BY window)
    """, (pool,))
    buckets = []
    for win, rem, reset, ts in rows:
        expiry = parse_dt(reset)
        if expiry and expiry > now:
            buckets.append(dict(window=win, remaining_pct=rem, reset_utc=reset, asof_utc=ts, stale=False))
    return sorted(buckets, key=lambda b: (WINDOW_ORDER.get(b["window"], 9), b["window"]))


def record_live_observations(
    con: sqlite3.Connection,
    paid_pools: list[dict[str, Any]],
    hermes_totals: dict[tuple[str, str], dict[str, int]],
    now: datetime,
) -> None:
    ts = iso_utc(now) or ""
    assert ts

    # Load previous latest snapshot per (pool, window) BEFORE inserting current
    prev_snaps: dict[tuple[str, str], tuple[float, str | None, str]] = {}
    for pool, win, rem, rst, pts in con.execute(
        """
        SELECT p.pool, p.window, p.remaining_pct, p.reset_utc, p.ts_utc
        FROM poll_snapshots p
        JOIN (
            SELECT pool, window, MAX(id) AS mid
            FROM poll_snapshots
            GROUP BY pool, window
        ) m ON p.id = m.mid
        """
    ).fetchall():
        prev_snaps[(pool, win)] = (float(rem), rst, pts)

    # Record current snapshots + live dynamic coupling pairs
    live_deltas: dict[tuple[str, str], float] = {}
    cur_resets: dict[tuple[str, str], str | None] = {}
    for p in paid_pools:
        pool = p["pool"]
        prov = p["provider"]
        src = p.get("source", "live")
        cur_by_win: dict[str, dict[str, Any]] = {}
        for b in p.get("buckets") or []:
            if b.get("stale"):
                continue
            win = b["window"]
            rem = float(b["remaining_pct"])
            rst = b.get("reset_utc")
            cur_by_win[win] = b
            cur_resets[(pool, win)] = rst
            prev = prev_snaps.get((pool, win))
            # Insert snapshot only if timestamp advanced or value changed
            con.execute(
                """
                INSERT INTO poll_snapshots (ts_utc, provider, pool, window, remaining_pct, reset_utc, source)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, prov, pool, win, rem, rst, src),
            )
            if prev and prev[1] == rst and rst is not None:
                delta = prev[0] - rem
                if 0.005 < delta < 50.0:
                    live_deltas[(pool, win)] = delta

        # Live coupling sample if BOTH 5h and weekly moved inside same reset windows
        # Physical invariant: 5h capacity <= weekly capacity, so d5 >= dw (reject async/replica lag!)
        d5 = live_deltas.get((pool, "5h"))
        dw = live_deltas.get((pool, "weekly"))
        if d5 and dw and d5 >= (dw * 0.99):
            con.execute(
                """
                INSERT OR IGNORE INTO coupling_samples
                (source_key, ts_utc, pool, delta_5h, delta_wk, source)
                VALUES (?, ?, ?, ?, ?, 'live_poll')
                """,
                (f"live_couple:{pool}:{ts}", ts, pool, d5, dw),
            )

    # Prune poll_snapshots & external_burn_events older than 7 days to keep DB compact
    cutoff = iso_utc(now - timedelta(days=7))
    # A monthly window can outlive the history cutoff. Keep only its latest valid reading.
    con.execute("""
        DELETE FROM poll_snapshots WHERE ts_utc < ? AND (
            reset_utc IS NULL OR reset_utc <= ? OR
            id NOT IN (SELECT MAX(id) FROM poll_snapshots GROUP BY pool, window)
        )
    """, (cutoff, ts))
    con.execute("DELETE FROM external_burn_events WHERE ts_utc < ?", (cutoff,))

    # Per-window watermarks (hermes:{pool}:{fam}:{win}) — ONLY advance on tick or window reset!
    # This prevents sub-tick polls and faster 5h ticks from discarding tokens accumulated for weekly/monthly.
    existing_wm = {
        row[0]: {
            "reset_utc": row[1],
            "input_tokens": row[2],
            "output_tokens": row[3],
            "cache_read_tokens": row[4],
            "cache_write_tokens": row[5],
            "reasoning_tokens": row[6],
            "total_tokens": row[7],
        }
        for row in con.execute(
            """
            SELECT source_key, reset_utc, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, reasoning_tokens, total_tokens
            FROM token_watermarks
            WHERE window != ''
            """
        ).fetchall()
    }

    def _upsert_wm(wm_key: str, pool: str, fam: str, win: str, rst: str | None, cur_t: dict[str, int]) -> None:
        con.execute(
            """
            INSERT INTO token_watermarks
            (source_key, ts_utc, pool, model_hint, window, reset_utc,
             input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, total_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                ts_utc=excluded.ts_utc,
                reset_utc=excluded.reset_utc,
                input_tokens=excluded.input_tokens,
                output_tokens=excluded.output_tokens,
                cache_read_tokens=excluded.cache_read_tokens,
                cache_write_tokens=excluded.cache_write_tokens,
                reasoning_tokens=excluded.reasoning_tokens,
                total_tokens=excluded.total_tokens
            """,
            (
                wm_key,
                ts,
                pool,
                fam,
                win,
                rst,
                cur_t.get("input_tokens", 0),
                cur_t.get("output_tokens", 0),
                cur_t.get("cache_read_tokens", 0),
                cur_t.get("cache_write_tokens", 0),
                cur_t.get("reasoning_tokens", 0),
                cur_t.get("total_tokens", 0),
            ),
        )

    # Initial monthly anchor for google-ai-ultra if no samples exist yet
    for p in paid_pools:
        if p["pool"] == "google-ai-ultra":
            cnt = con.execute(
                "SELECT COUNT(*) FROM token_cal_samples WHERE pool = 'google-ai-ultra'"
            ).fetchone()[0]
            if cnt == 0:
                mb = next((b for b in p.get("buckets") or [] if b["window"] == "monthly"), None)
                if mb:
                    used_pct = 100.0 - float(mb["remaining_pct"])
                    g_keys = [k for k in hermes_totals if k[0] == "google-ai-ultra"]
                    if used_pct >= 0.1 and g_keys:
                        agg = {
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cache_read_tokens": 0,
                            "cache_write_tokens": 0,
                            "reasoning_tokens": 0,
                            "total_tokens": 0,
                        }
                        primary_fam = g_keys[0][1]
                        for k in g_keys:
                            for f in agg:
                                agg[f] += hermes_totals[k].get(f, 0)
                        if agg["total_tokens"] > 0:
                            con.execute(
                                """
                                INSERT OR IGNORE INTO token_cal_samples
                                (source_key, ts_utc, pool, model_hint, window, delta_pct,
                                 input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                                 reasoning_tokens, total_tokens, source)
                                VALUES (?, ?, 'google-ai-ultra', ?, 'monthly', ?, ?, ?, ?, ?, ?, ?, 'hermes_month_anchor')
                                """,
                                (
                                    f"hermes_anchor:google-ai-ultra:{mb.get('reset_utc') or 'cur'}",
                                    ts,
                                    primary_fam,
                                    used_pct,
                                    agg["input_tokens"],
                                    agg["output_tokens"],
                                    agg["cache_read_tokens"],
                                    agg["cache_write_tokens"],
                                    agg["reasoning_tokens"],
                                    agg["total_tokens"],
                                ),
                            )

    # Group Hermes token totals by pool
    hermes_by_pool: dict[str, dict[str, dict[str, int]]] = {}
    for (pool, fam), cur_t in hermes_totals.items():
        hermes_by_pool.setdefault(pool, {})[fam] = cur_t

    # Per-window tick-accumulated live auto-pairing
    for (pool, win), cur_rst in cur_resets.items():
        fams = hermes_by_pool.get(pool)
        if not fams:
            # Pool is not tracked in Hermes state.db (e.g. agy); don't emit false external burns
            continue

        # Ensure every (pool, fam, win) watermark is bootstrapped and reset-aligned
        any_fresh = False
        deltas_by_fam: dict[str, dict[str, int]] = {}
        for fam, cur_t in fams.items():
            wm_key = f"hermes:{pool}:{fam}:{win}"
            prev_wm = existing_wm.get(wm_key)
            if prev_wm is None or (cur_rst is not None and prev_wm.get("reset_utc") != cur_rst):
                _upsert_wm(wm_key, pool, fam, win, cur_rst, cur_t)
                any_fresh = True
            else:
                dt = {
                    f: max(0, cur_t.get(f, 0) - int(prev_wm.get(f, 0)))
                    for f in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "total_tokens")
                }
                if dt["total_tokens"] > 0:
                    deltas_by_fam[fam] = dt

        # Only emit a sample and advance watermarks when THIS window actually ticked!
        dp = live_deltas.get((pool, win))
        if not dp or any_fresh:
            continue

        pool_tot = sum(d["total_tokens"] for d in deltas_by_fam.values())
        if pool_tot <= 0:
            # Quota dropped while local Hermes spent 0 tokens -> record external burn!
            con.execute(
                "INSERT INTO external_burn_events (ts_utc, pool, window, delta_pct) VALUES (?, ?, ?, ?)",
                (ts, pool, win, dp),
            )
            continue

        # Pick dominant model family and require >= 85% single-model purity so mixed ticks stay clean
        dom_fam, dom_dt = max(deltas_by_fam.items(), key=lambda kv: kv[1]["total_tokens"])
        if dom_dt["total_tokens"] / pool_tot >= 0.85:
            con.execute(
                """
                INSERT OR IGNORE INTO token_cal_samples
                (source_key, ts_utc, pool, model_hint, window, delta_pct,
                 input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                 reasoning_tokens, total_tokens, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'live_auto_pair')
                """,
                (
                    f"live_cal:{pool}:{dom_fam}:{win}:{ts}",
                    ts,
                    pool,
                    dom_fam,
                    win,
                    dp,
                    dom_dt["input_tokens"],
                    dom_dt["output_tokens"],
                    dom_dt["cache_read_tokens"],
                    dom_dt["cache_write_tokens"],
                    dom_dt["reasoning_tokens"],
                    dom_dt["total_tokens"],
                ),
            )

        # Advance ONLY this window's watermarks now that the tick was accounted for
        for fam, cur_t in fams.items():
            _upsert_wm(f"hermes:{pool}:{fam}:{win}", pool, fam, win, cur_rst, cur_t)


def compute_coupling_stats(con: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Compute robust 5h/weekly coupling ratio per pool (ignoring impossible d5 < dw async lag)."""
    grouped: dict[str, list[tuple[float, float, str]]] = {}
    for pool, d5, dw, src in con.execute(
        "SELECT pool, delta_5h, delta_wk, source FROM coupling_samples"
    ).fetchall():
        d5_f = float(d5 or 0)
        dw_f = float(dw or 0)
        if dw_f > 0 and d5_f >= (dw_f * 0.99):
            grouped.setdefault(str(pool), []).append((d5_f, dw_f, str(src or "")))

    out: dict[str, dict[str, Any]] = {}
    for pool, items in grouped.items():
        ratios = sorted(d5 / dw for d5, dw, _ in items)
        mid = len(ratios) // 2
        median_k = ratios[mid] if len(ratios) % 2 == 1 else (ratios[mid - 1] + ratios[mid]) / 2.0
        s5 = sum(d5 for d5, _, _ in items)
        sw = sum(dw for _, dw, _ in items)
        out[pool] = {
            "ratio_5h_to_wk": round(median_k, 3),
            "sum_delta_5h": round(s5, 4),
            "sum_delta_wk": round(sw, 4),
            "samples_n": len(items),
            "sources": sorted(set(src for _, _, src in items)),
        }
    return out


def apply_dynamic_coupling(
    pool_entry: dict[str, Any],
    coupling_stats: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compute effective usable capacity across coupled 5h/weekly windows."""
    pool = pool_entry["pool"]
    buckets = {b["window"]: b for b in (pool_entry.get("buckets") or []) if not b.get("stale")}
    b5 = buckets.get("5h")
    bw = buckets.get("weekly")
    cstat = coupling_stats.get(pool)
    k = cstat["ratio_5h_to_wk"] if cstat else None

    if not b5 or not bw:
        # Single-window pool (e.g., monthly)
        only = next(iter(buckets.values()), None)
        if only:
            only["effective_pct"] = only["remaining_pct"]
            only["phantom_pct"] = 0.0
            only["binding"] = only["window"]
        return {
            "ratio_5h_to_wk": k,
            "samples_n": cstat["samples_n"] if cstat else 0,
            "binding": only["window"] if only else "none",
            "binding_reset_utc": only.get("reset_utc") if only else None,
            "effective_5h_pct": None,
            "phantom_5h_pct": 0.0,
            "effective_wk_now_pct": None,
            "sources": cstat["sources"] if cstat else [],
        }

    r5 = float(b5["remaining_pct"])
    rw = float(bw["remaining_pct"])

    if k is not None and k > 0:
        wk_implied_5h = min(100.0, rw * k)
        eff_5h = min(r5, wk_implied_5h)
        phantom_5h = max(0.0, r5 - eff_5h)
        eff_wk_now = min(rw, r5 / k)
        if rw <= 0.01 or r5 <= 0.01:
            binding = "exhausted"
            binding_reset = bw.get("reset_utc") if rw <= 0.01 else b5.get("reset_utc")
        elif phantom_5h > 0.05:
            binding = "weekly"
            binding_reset = bw.get("reset_utc")
        elif r5 < wk_implied_5h - 0.05:
            binding = "5h"
            binding_reset = b5.get("reset_utc")
        else:
            binding = "balanced"
            binding_reset = b5.get("reset_utc") or bw.get("reset_utc")
    else:
        # Uncalibrated ratio: still apply exact zero-weekly hard floor!
        if rw <= 0.01:
            eff_5h = 0.0
            phantom_5h = r5
            eff_wk_now = 0.0
            binding = "weekly"
            binding_reset = bw.get("reset_utc")
        else:
            eff_5h = r5
            phantom_5h = 0.0
            eff_wk_now = rw
            binding = "uncalibrated"
            binding_reset = b5.get("reset_utc") or bw.get("reset_utc")

    b5["effective_pct"] = round(eff_5h, 4)
    b5["phantom_pct"] = round(phantom_5h, 4)
    b5["binding"] = binding
    bw["effective_pct"] = round(rw, 4)
    bw["phantom_pct"] = 0.0
    bw["usable_in_cur_5h_pct"] = round(eff_wk_now, 4)
    bw["binding"] = binding

    return {
        "ratio_5h_to_wk": k,
        "samples_n": cstat["samples_n"] if cstat else 0,
        "binding": binding,
        "binding_reset_utc": binding_reset,
        "effective_5h_pct": round(eff_5h, 4),
        "phantom_5h_pct": round(phantom_5h, 4),
        "effective_wk_now_pct": round(eff_wk_now, 4),
        "sources": cstat["sources"] if cstat else [],
    }


def _solve_linear(A: list[list[float]], b: list[float]) -> list[float] | None:
    """Solve small dense linear system Ax = b via Gauss-Jordan with partial pivoting."""
    n = len(b)
    M = [A[i][:] + [b[i]] for i in range(n)]
    for col in range(n):
        piv_row = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv_row][col]) < 1e-12:
            return None
        M[col], M[piv_row] = M[piv_row], M[col]
        piv = M[col][col]
        M[col] = [v / piv for v in M[col]]
        for r in range(n):
            if r != col:
                f = M[r][col]
                if f != 0.0:
                    M[r] = [M[r][j] - f * M[col][j] for j in range(n + 1)]
    return [M[i][n] for i in range(n)]


def fit_nnls_cost_model(samples: list[tuple[float, int, int, int, int]]) -> dict[str, Any] | None:
    """Fit exact nonnegative linear model: delta_pct ~ w_in*(in/1M) + w_cr*(cr/1M) + w_cw*(cw/1M) + w_out*(out/1M).

    Because there are at most 4 channels, enumerating all non-empty active subsets gives the exact
    global NNLS optimum with zero external dependencies.
    """
    if len(samples) < 6:
        return None
    y = [float(s[0]) for s in samples]
    ym = sum(y) / len(y)
    sst = sum((yi - ym) ** 2 for yi in y)
    if sst <= 1e-9:
        return None

    all_channels = ["in", "cache_read", "cache_write", "out"]
    raw_cols = [
        [float(s[1]) / 1e6 for s in samples],
        [float(s[3]) / 1e6 for s in samples],
        [float(s[4]) / 1e6 for s in samples],
        [float(s[2]) / 1e6 for s in samples],
    ]
    active_idx = [i for i, col in enumerate(raw_cols) if sum(col) > 1e-6]
    if not active_idx:
        return None

    best_sse = float("inf")
    best_weights: dict[str, float] | None = None
    n_act = len(active_idx)
    for mask in range(1, 1 << n_act):
        sub = [active_idx[bit] for bit in range(n_act) if (mask & (1 << bit))]
        m = len(sub)
        if m >= len(samples):
            continue
        A = [[0.0] * m for _ in range(m)]
        b = [0.0] * m
        for row_i in range(len(samples)):
            yi = y[row_i]
            vals = [raw_cols[c][row_i] for c in sub]
            for i in range(m):
                b[i] += vals[i] * yi
                for j in range(m):
                    A[i][j] += vals[i] * vals[j]
        sol = _solve_linear(A, b)
        if not sol or any(w < 0.0 for w in sol):
            continue
        sse = 0.0
        for row_i in range(len(samples)):
            pred = sum(sol[k] * raw_cols[sub[k]][row_i] for k in range(m))
            sse += (y[row_i] - pred) ** 2
        if sse < best_sse:
            best_sse = sse
            best_weights = {all_channels[sub[k]]: round(sol[k], 4) for k in range(m) if sol[k] > 1e-6}

    if not best_weights:
        return None
    r2 = 1.0 - (best_sse / sst)
    if r2 < 0.35:
        return None

    caps = {k: int(round((100.0 / w) * 1e6)) for k, w in best_weights.items() if w > 0}
    ratios: dict[str, float] = {}
    base_in = best_weights.get("in")
    if base_in and base_in > 0:
        for k, w in best_weights.items():
            if k != "in":
                ratios[k] = round(w / base_in, 2)

    return {
        "r2": round(r2, 3),
        "n": len(samples),
        "pct_per_1m": best_weights,
        "pure_100pct_cap": caps,
        "ratios_vs_in": ratios,
    }


def compute_token_calibrations(
    con: sqlite3.Connection,
    paid_pools: list[dict[str, Any]],
    coupling_stats: dict[str, dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Build per-pool, per-model token-to-quota calibration, weighted equiv, spread, and NNLS cost model."""
    now = now or utc_now()
    day_ago = iso_utc(now - timedelta(hours=24))

    ext_burn_by_pool: dict[str, float] = {}
    for pool, sdp in con.execute(
        "SELECT pool, SUM(delta_pct) FROM external_burn_events WHERE ts_utc >= ? GROUP BY pool",
        (day_ago,),
    ).fetchall():
        ext_burn_by_pool[str(pool)] = round(float(sdp or 0.0), 2)

    raw_rows = con.execute(
        """
        SELECT pool, model_hint, window, delta_pct,
               input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
               reasoning_tokens, total_tokens, source
        FROM token_cal_samples
        WHERE delta_pct > 0
        """
    ).fetchall()

    grouped: dict[tuple[str, str, str], list[tuple[Any, ...]]] = {}
    for row in raw_rows:
        grouped.setdefault((str(row[0]), str(row[1]), str(row[2])), []).append(row)

    raw_map: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for (pool, mod, win), srows in grouped.items():
        dp_f = sum(float(r[3]) for r in srows)
        if dp_f <= 0:
            continue
        inp_sum = sum(int(r[4] or 0) for r in srows)
        out_sum = sum(int(r[5] or 0) for r in srows)
        cr_sum = sum(int(r[6] or 0) for r in srows)
        cw_sum = sum(int(r[7] or 0) for r in srows)
        tot_sum = sum(int(r[9] or 0) for r in srows)
        io_sum = inp_sum + out_sum
        eq_sum = sum(weighted_equiv_tokens(r[4], r[5], r[6], r[7]) for r in srows)
        srcs = sorted(set(str(r[10] or "") for r in srows if r[10]))

        # Distribution spread (IQR% on billing-weighted equiv tokens per 1%)
        per_sample_eq = sorted(weighted_equiv_tokens(r[4], r[5], r[6], r[7]) / float(r[3]) for r in srows)
        iqr_pct = None
        if len(per_sample_eq) >= 4:
            med = per_sample_eq[len(per_sample_eq) // 2]
            q25 = per_sample_eq[len(per_sample_eq) // 4]
            q75 = per_sample_eq[(3 * len(per_sample_eq)) // 4]
            if med > 0:
                iqr_pct = round(((q75 - q25) / med) * 100.0, 1)

        all_in = inp_sum + cr_sum
        cache_hit_pct = round((cr_sum / all_in) * 100.0, 1) if all_in > 0 else 0.0

        cost_model = fit_nnls_cost_model(
            [(float(r[3]), int(r[4] or 0), int(r[5] or 0), int(r[6] or 0), int(r[7] or 0)) for r in srows]
        )

        n_cnt = len(srows)
        if n_cnt >= 10 and ((cost_model and cost_model["r2"] >= 0.70) or (iqr_pct is not None and iqr_pct <= 75.0)):
            conf = "HIGH"
        elif n_cnt >= 4 and (iqr_pct is None or iqr_pct <= 130.0):
            conf = "MED"
        else:
            conf = "LOW"

        raw_map.setdefault((pool, mod), {})[win] = {
            "samples_n": n_cnt,
            "sum_delta_pct": round(dp_f, 4),
            "tot_per_1pct": round(tot_sum / dp_f, 1),
            "eq_per_1pct": round(eq_sum / dp_f, 1),
            "io_per_1pct": round(io_sum / dp_f, 1),
            "out_per_1pct": round(out_sum / dp_f, 1),
            "full_100pct_tot": int(round((tot_sum / dp_f) * 100.0)),
            "full_100pct_eq": int(round((eq_sum / dp_f) * 100.0)),
            "full_100pct_io": int(round((io_sum / dp_f) * 100.0)),
            "full_100pct_out": int(round((out_sum / dp_f) * 100.0)),
            "cache_hit_pct": cache_hit_pct,
            "iqr_pct": iqr_pct,
            "confidence": conf,
            "cost_model": cost_model,
            "sources": srcs,
            "derived": False,
        }

    pool_lookup = {p["pool"]: p for p in paid_pools}
    by_pool: dict[str, list[dict[str, Any]]] = {}

    for (pool, mod), win_map in sorted(raw_map.items()):
        cstat = coupling_stats.get(pool)
        k = cstat["ratio_5h_to_wk"] if cstat else None

        # Cross-derive missing coupled window if ratio k is known
        if k and "5h" in win_map and "weekly" not in win_map:
            w5 = win_map["5h"]
            win_map["weekly"] = {
                "samples_n": w5["samples_n"],
                "sum_delta_pct": round(w5["sum_delta_pct"] / k, 4),
                "tot_per_1pct": round(w5["tot_per_1pct"] * k, 1),
                "eq_per_1pct": round(w5["eq_per_1pct"] * k, 1),
                "io_per_1pct": round(w5["io_per_1pct"] * k, 1),
                "out_per_1pct": round(w5["out_per_1pct"] * k, 1),
                "full_100pct_tot": int(round(w5["full_100pct_tot"] * k)),
                "full_100pct_eq": int(round(w5["full_100pct_eq"] * k)),
                "full_100pct_io": int(round(w5["full_100pct_io"] * k)),
                "full_100pct_out": int(round(w5["full_100pct_out"] * k)),
                "cache_hit_pct": w5["cache_hit_pct"],
                "iqr_pct": w5["iqr_pct"],
                "confidence": w5["confidence"],
                "cost_model": None,
                "sources": w5["sources"] + ["derived_via_k"],
                "derived": True,
            }
        elif k and "weekly" in win_map and "5h" not in win_map:
            ww = win_map["weekly"]
            win_map["5h"] = {
                "samples_n": ww["samples_n"],
                "sum_delta_pct": round(ww["sum_delta_pct"] * k, 4),
                "tot_per_1pct": round(ww["tot_per_1pct"] / k, 1),
                "eq_per_1pct": round(ww["eq_per_1pct"] / k, 1),
                "io_per_1pct": round(ww["io_per_1pct"] / k, 1),
                "out_per_1pct": round(ww["out_per_1pct"] / k, 1),
                "full_100pct_tot": int(round(ww["full_100pct_tot"] / k)),
                "full_100pct_eq": int(round(ww["full_100pct_eq"] / k)),
                "full_100pct_io": int(round(ww["full_100pct_io"] / k)),
                "full_100pct_out": int(round(ww["full_100pct_out"] / k)),
                "cache_hit_pct": ww["cache_hit_pct"],
                "iqr_pct": ww["iqr_pct"],
                "confidence": ww["confidence"],
                "cost_model": None,
                "sources": ww["sources"] + ["derived_via_k"],
                "derived": True,
            }

        # Estimate usable remaining tokens right now using dynamic coupled capacity!
        p_obj = pool_lookup.get(pool)
        rem_est: dict[str, Any] = {}
        if p_obj:
            bmap = {b["window"]: b for b in (p_obj.get("buckets") or []) if not b.get("stale")}
            cands_tot = []
            cands_eq = []
            cands_io = []
            cands_out = []
            for win_name, wcal in win_map.items():
                b = bmap.get(win_name)
                if not b:
                    continue
                pct = float(b["remaining_pct"])
                rem_est[win_name] = {
                    "raw_pct": round(pct, 2),
                    "raw_tot": int(round(pct * wcal["tot_per_1pct"])),
                    "raw_eq": int(round(pct * wcal["eq_per_1pct"])),
                    "raw_io": int(round(pct * wcal["io_per_1pct"])),
                    "raw_out": int(round(pct * wcal["out_per_1pct"])),
                }
                cands_tot.append((int(round(pct * wcal["tot_per_1pct"])), win_name))
                cands_eq.append((int(round(pct * wcal["eq_per_1pct"])), win_name))
                cands_io.append((int(round(pct * wcal["io_per_1pct"])), win_name))
                cands_out.append((int(round(pct * wcal["out_per_1pct"])), win_name))
            if cands_tot:
                usable_tot, bind_w = min(cands_tot, key=lambda x: x[0])
                usable_eq = min(cands_eq, key=lambda x: x[0])[0]
                usable_io = min(cands_io, key=lambda x: x[0])[0]
                usable_out = min(cands_out, key=lambda x: x[0])[0]
                rem_est["usable_now"] = {
                    "tot": usable_tot,
                    "eq": usable_eq,
                    "io": usable_io,
                    "out": usable_out,
                    "binding_window": bind_w,
                }

        # Pick best representative confidence / cost_model for summary row
        primary_win = next((w for w in ("monthly", "5h", "weekly") if w in win_map and not win_map[w].get("derived")), None)
        if not primary_win and win_map:
            primary_win = next(iter(win_map))
        pw = win_map.get(primary_win) if primary_win else None
        best_cm = next((win_map[w]["cost_model"] for w in ("monthly", "5h", "weekly") if w in win_map and win_map[w].get("cost_model")), None)

        by_pool.setdefault(pool, []).append(
            {
                "model": mod,
                "windows": win_map,
                "remaining_est": rem_est,
                "confidence": pw["confidence"] if pw else "LOW",
                "iqr_pct": pw["iqr_pct"] if pw else None,
                "cache_hit_pct": pw["cache_hit_pct"] if pw else 0.0,
                "cost_model": best_cm,
                "ext_burn_pct_24h": ext_burn_by_pool.get(pool, 0.0),
            }
        )
    return by_pool


def compute_burn_rates(
    con: sqlite3.Connection,
    pool: str,
    window: str,
    reset_utc: str | None,
    window_minutes: int,
    min_points: int,
    min_minutes: int,
    now: datetime,
    rate_since_utc: str | None = None,
) -> dict[str, Any]:
    cutoff = now - timedelta(minutes=window_minutes)
    if rate_since_utc:
        rs = parse_dt(rate_since_utc)
        if rs and rs > cutoff:
            cutoff = rs
    rows = con.execute(
        """
        SELECT ts_utc, remaining_pct, reset_utc
        FROM poll_snapshots
        WHERE pool = ? AND window = ? AND ts_utc >= ?
        ORDER BY id ASC
        """,
        (pool, window, iso_utc(cutoff)),
    ).fetchall()

    # Keep only contiguous tail matching current reset_utc without refill jumps
    pts: list[tuple[datetime, float]] = []
    for ts_s, rem, rst in rows:
        if reset_utc is not None and rst is not None and rst != reset_utc:
            pts.clear()
            continue
        dt = parse_dt(ts_s)
        if not dt:
            continue
        rem_f = float(rem)
        if pts and rem_f > pts[-1][1] + 0.05:
            pts.clear()
        if pts and dt <= pts[-1][0]:
            continue
        pts.append((dt, rem_f))

    n = len(pts)
    delta_win = round(pts[-1][1] - pts[0][1], 2) if n >= 2 else 0.0
    if n < min_points:
        return {"ready": False, "points": n, "min_points": min_points, "rate_pct_per_h": None, "delta_pct": delta_win}
    span_min = (pts[-1][0] - pts[0][0]).total_seconds() / 60.0
    if span_min < min_minutes:
        return {"ready": False, "points": n, "min_points": min_points, "rate_pct_per_h": None, "delta_pct": delta_win}

    t0 = pts[0][0]
    xs = [(t - t0).total_seconds() / 3600.0 for t, _ in pts]
    ys = [v for _, v in pts]
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    rate = 0.0 if den <= 1e-12 else max(0.0, -(num / den))
    return {
        "ready": True,
        "points": n,
        "min_points": min_points,
        "span_min": round(span_min, 1),
        "rate_pct_per_h": round(rate, 3),
        "delta_pct": delta_win,
    }


# ---------------------------------------------------------------------------
# Provider Router evaluation stats, FreePool inventory & Local inference checks
# ---------------------------------------------------------------------------
def read_eval_summary(history_db: Path) -> dict[str, Any]:
    if not history_db.exists():
        return {"by_pool": {}, "totals": {"work": 0, "accepted": 0, "partial": 0, "rejected": 0, "blocked": 0}}
    try:
        src = sqlite3.connect(f"file:{history_db}?mode=ro", uri=True)
        ev_rows = src.execute(
            """
            SELECT provider, requested, outcome, COUNT(*),
                   SUM(COALESCE(total_tokens, 0)),
                   SUM(CASE WHEN COALESCE(total_tokens, 0) > 0 THEN 1 ELSE 0 END),
                   AVG(CASE WHEN elapsed_ms > 0 THEN elapsed_ms END),
                   SUM(CASE WHEN elapsed_ms > 0 THEN 1 ELSE 0 END)
            FROM events
            WHERE kind = 'work'
            GROUP BY provider, requested, outcome
            """
        ).fetchall()
        asgn_rows = src.execute("SELECT spec, result, decision FROM assignments").fetchall()
        src.close()
    except sqlite3.Error:
        return {"by_pool": {}, "totals": {"work": 0, "accepted": 0, "partial": 0, "rejected": 0, "blocked": 0}}

    by_pool: dict[str, dict[str, Any]] = {}
    totals = {"work": 0, "accepted": 0, "partial": 0, "rejected": 0, "blocked": 0}

    def map_pool(prov: str, req: str) -> str:
        r = (req or "").lower()
        if prov == "agy":
            if "claude" in r or "opus" in r or "sonnet" in r or "gpt" in r:
                return "agy:Claude and GPT models"
            return "agy:Gemini Models"
        if prov == "openai-codex":
            return "openai-codex"
        return prov or "unknown"

    for prov, req, outcome, cnt, toks, met_cnt, avg_ms, timed_cnt in ev_rows:
        pool = map_pool(prov, req)
        ent = by_pool.setdefault(
            pool,
            {"accepted": 0, "partial": 0, "rejected": 0, "blocked": 0, "metered_acc": 0, "total_tokens": 0, "ms_sum": 0.0, "ms_cnt": 0, "models": {}},
        )
        c = int(cnt)
        totals["work"] += c
        if outcome in ent:
            ent[outcome] += c
            totals[outcome] += c
        if outcome == "accepted":
            ent["metered_acc"] += int(met_cnt or 0)
            ent["total_tokens"] += int(toks or 0)
        if avg_ms and timed_cnt:
            ent["ms_sum"] += float(avg_ms) * int(timed_cnt)
            ent["ms_cnt"] += int(timed_cnt)
        fam = model_family(req, pool)
        m = ent["models"].setdefault(fam, {"accepted": 0, "partial": 0, "rejected": 0, "blocked": 0, "tokens": 0})
        if outcome in m:
            m[outcome] += c
        m["tokens"] += int(toks or 0)

    # Include blocked assignments (which stay journal-only in assignments table)
    for sp_s, rs_s, dc_s in asgn_rows:
        try:
            sp = json.loads(sp_s) if sp_s else {}
            dc = json.loads(dc_s) if dc_s else {}
        except ValueError:
            continue
        if dc.get("verdict") == "blocked":
            pool = sp.get("pool") or map_pool(sp.get("provider", ""), sp.get("requested", ""))
            ent = by_pool.setdefault(
                pool,
                {"accepted": 0, "partial": 0, "rejected": 0, "blocked": 0, "metered_acc": 0, "total_tokens": 0, "ms_sum": 0.0, "ms_cnt": 0, "models": {}},
            )
            ent["blocked"] += 1
            totals["blocked"] += 1

    for ent in by_pool.values():
        ent["avg_ms"] = int(round(ent["ms_sum"] / ent["ms_cnt"])) if ent["ms_cnt"] else None
        ent["avg_tok_per_accept"] = int(round(ent["total_tokens"] / ent["metered_acc"])) if ent["metered_acc"] and ent["total_tokens"] else None
        del ent["ms_sum"]
        del ent["ms_cnt"]
        del ent["metered_acc"]

    return {"by_pool": by_pool, "totals": totals}


def _percentile(vals: list[float], p: float) -> int | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return int(round(s[idx]))


_OPENROUTER_MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9~_./:+-]{1,150}\Z")
_CF_ACCOUNT_ID_RE = re.compile(r"^[a-fA-F0-9]{16,64}$")
_REMOVED_PAYG_PROVIDERS = frozenset({"mistral", "ollama", "huggingface", "sambanova", "siliconflow"})


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _has_cloudflare_account_id(fp_dir: Path) -> bool:
    acct_file = fp_dir / "cloudflare-account-id.txt"
    if acct_file.exists():
        try:
            if _CF_ACCOUNT_ID_RE.match(acct_file.read_text(encoding="utf-8-sig").strip()):
                return True
        except OSError:
            pass
    env_val = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    return bool(_CF_ACCOUNT_ID_RE.match(env_val))


def _is_openrouter_rolling_alias(model_id: str) -> bool:
    return model_id.startswith("~") and model_id.endswith("-latest:free")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _read_eval_jsonl_rows(eval_jsonl_file: Path | None) -> list[dict[str, Any]]:
    if not eval_jsonl_file or not eval_jsonl_file.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = eval_jsonl_file.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("outcome") == "skipped":
            continue
        rows.append(obj)
    return rows


def refresh_openrouter_free_catalog(
    fp_dir: Path,
    now: datetime | None = None,
    max_age_hours: float = 6.0,
    fetch_fn: Any = None,
) -> dict[str, Any] | None:
    """Refresh OpenRouter's public zero-key :free model catalog and track daily rotation diffs."""
    now = now or utc_now()
    cat_path = fp_dir / "catalog-openrouter.json"
    existing: dict[str, Any] | None = None
    if cat_path.exists():
        try:
            parsed = json.loads(cat_path.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                existing = parsed
        except (OSError, ValueError):
            existing = None

    existing_valid = (
        existing is not None
        and existing.get("status") == "public_catalog"
        and isinstance(existing.get("models"), list)
        and len(existing["models"]) > 0
    )

    if existing is not None and existing_valid and max_age_hours > 0:
        cat_dt = parse_dt(existing.get("utc"))
        if cat_dt is not None and (now - cat_dt).total_seconds() < max_age_hours * 3600.0:
            return existing

    t0 = time.perf_counter()
    try:
        if fetch_fn is not None:
            raw = fetch_fn()
        else:
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/models",
                headers={"User-Agent": "Provider-Router-Usage-Meter/1.0"},
                method="GET",
            )
            opener = urllib.request.build_opener(_NoRedirectHandler())
            with opener.open(req, timeout=8) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("data"), list):
            return existing
    except Exception:
        return existing
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    models_set: set[str] = set()
    free_set: set[str] = set()
    for item in raw["data"]:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "")
        if not _OPENROUTER_MODEL_ID_RE.fullmatch(mid):
            continue
        models_set.add(mid)
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        if (
            (mid.endswith(":free") or mid == "openrouter/free")
            and str(pricing.get("prompt")) == "0"
            and str(pricing.get("completion")) == "0"
        ):
            free_set.add(mid)

    models = sorted(models_set)
    free = sorted(free_set)
    if not models:
        return existing
    updated: dict[str, Any] = {
        "provider": "openrouter",
        "utc": iso_utc(now),
        "status": "public_catalog",
        "elapsed_ms": elapsed_ms,
        "models": models,
        "zero_price_candidates": free,
    }
    if existing is not None and existing_valid:
        prev_free = sorted(set(str(x) for x in (existing.get("zero_price_candidates") or []) if x))
        added = [m for m in free if m not in prev_free]
        removed = [m for m in prev_free if m not in free]
        prev_diff = existing.get("rotation_diff") if isinstance(existing.get("rotation_diff"), dict) else {}
        prev_changed_utc = prev_diff.get("changed_utc")
        updated["prev_zero_price_candidates"] = prev_free
        updated["rotation_diff"] = {
            "added": added,
            "removed": removed,
            "changed_utc": iso_utc(now) if (added or removed) else prev_changed_utc,
        }

    tmp_path = cat_path.with_name(f".{cat_path.name}.{os.getpid()}.tmp")
    try:
        fp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps(updated, indent=2), encoding="utf-8")
        os.replace(tmp_path, cat_path)
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return existing
    return updated


def read_freepool_endpoints(
    fp_dir: Path,
    history_db: Path | None = None,
    openrouter_live: dict[str, Any] | None = None,
    now: datetime | None = None,
    eval_jsonl_file: Path | None = None,
) -> list[dict[str, Any]]:
    now = now or utc_now()
    day_ago = now - timedelta(hours=24)

    perf_by_prov: dict[str, list[dict[str, Any]]] = {}
    perf_file = fp_dir / "performance.jsonl"
    if perf_file.exists():
        for line in perf_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                o = json.loads(line)
                if not isinstance(o, dict) or o.get("outcome") == "skipped":
                    continue
                perf_by_prov.setdefault(str(o.get("provider", "")), []).append(o)
            except ValueError:
                continue

    gp_by_prov: dict[str, list[dict[str, Any]]] = {}
    for o in _read_eval_jsonl_rows(eval_jsonl_file):
        gp_by_prov.setdefault(str(o.get("provider", "")), []).append(o)

    # Also pull quiz records from history.sqlite3 so latency/congestion/tok/s reflect real workloads!
    quiz_by_prov: dict[str, list[dict[str, Any]]] = {}
    if history_db and history_db.exists():
        try:
            src = sqlite3.connect(f"file:{history_db}?mode=ro", uri=True)
            for row in src.execute(
                """
                SELECT provider, requested, actual, outcome, correct, possible, elapsed_ms, input_tokens, output_tokens, utc
                FROM events WHERE kind = 'quiz'
                """
            ).fetchall():
                req_m = str(row[1] or "").strip()
                act_m = str(row[2] or "").strip()
                quiz_by_prov.setdefault(str(row[0]), []).append(
                    {
                        "model": act_m or req_m or "unknown",
                        "requested": req_m,
                        "actual": act_m,
                        "outcome": row[3],
                        "correct": row[4],
                        "possible": row[5],
                        "elapsed_ms": row[6],
                        "input_tokens": row[7],
                        "output_tokens": row[8],
                        "utc": row[9],
                    }
                )
            src.close()
        except sqlite3.Error:
            pass

    entries: list[dict[str, Any]] = []
    for pid, meta in FREEPOOL_META.items():
        is_keyless = bool(meta.get("keyless"))
        key_saved = (fp_dir / f"{pid}.dpapi").exists()
        has_key = key_saved or is_keyless
        auth_mode = "keyless" if is_keyless else ("api_key" if key_saved else "missing")
        cat_path = fp_dir / f"catalog-{pid}.json"
        cat_status = "missing"
        model_count = 0
        free_count = 0
        cat_utc = None
        catalog_sample: list[str] = []
        cd: dict[str, Any] = {}
        if cat_path.exists():
            try:
                parsed_cd = json.loads(cat_path.read_text(encoding="utf-8-sig"))
                if isinstance(parsed_cd, dict):
                    cd = parsed_cd
                cat_status = str(cd.get("status") or "unknown")
                raw_models = cd.get("models")
                cmods = list(raw_models) if isinstance(raw_models, list) else []
                raw_free = cd.get("zero_price_candidates")
                cfree = list(raw_free) if isinstance(raw_free, list) else []
                model_count = len(cmods)
                free_count = len(cfree)
                cat_utc = cd.get("utc")
                catalog_sample = [str(m) for m in cmods[:5]]
            except (OSError, ValueError):
                cat_status = "parse_error"

        runs = perf_by_prov.get(pid, [])
        quizzes = quiz_by_prov.get(pid, [])
        gp_runs = gp_by_prov.get(pid, [])
        passes = sum(1 for r in runs if r.get("outcome") == "pass")
        gp_answered = any(g.get("outcome") == "answered" for g in gp_runs)
        tok_in = (
            sum(_safe_int(r.get("input_tokens")) for r in runs)
            + sum(_safe_int(q.get("input_tokens")) for q in quizzes)
            + sum(_safe_int(g.get("input_tokens")) for g in gp_runs)
        )
        tok_out = (
            sum(_safe_int(r.get("output_tokens")) for r in runs)
            + sum(_safe_int(q.get("output_tokens")) for q in quizzes)
            + sum(_safe_int(g.get("output_tokens")) for g in gp_runs)
        )
        last_run = runs[-1] if runs else None
        last_outcome = last_run.get("outcome") if last_run else None
        last_ms = last_run.get("elapsed_ms") if last_run else None
        last_utc = last_run.get("utc") if last_run else None
        if gp_runs:
            last_gp = gp_runs[-1]
            gp_dt = parse_dt(last_gp.get("utc"))
            run_dt = parse_dt(last_utc)
            if last_run is None or (gp_dt and (run_dt is None or gp_dt >= run_dt)):
                last_outcome = last_gp.get("outcome")
                last_ms = last_gp.get("ms") if last_gp.get("ms") is not None else last_gp.get("elapsed_ms")
                last_utc = last_gp.get("utc")

        # Calls in last 24h UTC and current UTC year-month across pings + quizzes + eval_jsonl
        now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
        used_today = 0
        used_month = 0
        for ev in runs + quizzes + gp_runs:
            if ev.get("outcome") == "skipped":
                continue
            dt = parse_dt(ev.get("utc"))
            if dt:
                if dt >= day_ago:
                    used_today += 1
                if dt.year == now_utc.year and dt.month == now_utc.month:
                    used_month += 1

        # Latency, throughput & congestion metrics (excluding HTTP_404 bad-model-ID from congestion!)
        all_lat_ms: list[float] = []
        valid_attempts = 0
        congestion_errs = 0
        tps_vals: list[float] = []
        per_model: dict[str, dict[str, Any]] = {}

        for r in runs:
            m = str(r.get("model") or "unknown")
            outc = str(r.get("outcome") or "")
            ms_f = _safe_float(r.get("elapsed_ms"))
            pm = per_model.setdefault(
                m,
                {"model": m, "ping_runs": 0, "ping_passes": 0, "quiz_runs": 0, "quiz_corr": 0, "quiz_poss": 0, "quiz_outcome": None, "quiz_score": None, "lat_ms": [], "tps": [], "server_errs": 0, "last_outcome": None},
            )
            pm["ping_runs"] += 1
            if outc == "pass":
                pm["ping_passes"] += 1
            pm["last_outcome"] = outc
            if outc != "HTTP_404":
                valid_attempts += 1
                if outc in ("timeout", "failed", "HTTP_503", "HTTP_502", "HTTP_504", "HTTP_429"):
                    congestion_errs += 1
                    pm["server_errs"] += 1
                if ms_f is not None and ms_f > 0:
                    all_lat_ms.append(ms_f)
                    pm["lat_ms"].append(ms_f)
            ot = _safe_int(r.get("output_tokens"))
            if ot >= 15 and ms_f is not None and ms_f > 0:
                rate = ot / (ms_f / 1000.0)
                tps_vals.append(rate)
                pm["tps"].append(rate)

        for q in quizzes:
            m = str(q.get("model") or "unknown")
            outc = str(q.get("outcome") or "")
            ms_f = _safe_float(q.get("elapsed_ms"))
            pm = per_model.setdefault(
                m,
                {"model": m, "ping_runs": 0, "ping_passes": 0, "quiz_runs": 0, "quiz_corr": 0, "quiz_poss": 0, "quiz_outcome": None, "quiz_score": None, "lat_ms": [], "tps": [], "server_errs": 0, "last_outcome": None},
            )
            pm["quiz_runs"] += 1
            pm["quiz_outcome"] = outc
            q_poss = _safe_int(q.get("possible"))
            if q_poss > 0:
                pm["quiz_corr"] += _safe_int(q.get("correct"))
                pm["quiz_poss"] += q_poss
                pm["quiz_score"] = f"{pm['quiz_corr']}/{pm['quiz_poss']}"
            if outc != "HTTP_404":
                valid_attempts += 1
                if outc in ("timeout", "failed", "HTTP_503", "HTTP_502", "HTTP_504", "HTTP_429"):
                    congestion_errs += 1
                    pm["server_errs"] += 1
                if ms_f is not None and ms_f > 0:
                    all_lat_ms.append(ms_f)
                    pm["lat_ms"].append(ms_f)
            ot = _safe_int(q.get("output_tokens"))
            if ot >= 15 and ms_f is not None and ms_f > 0:
                rate = ot / (ms_f / 1000.0)
                tps_vals.append(rate)
                pm["tps"].append(rate)

        for g in gp_runs:
            act_m = str(g.get("actual") or "").strip()
            req_m = str(g.get("requested") or "").strip()
            m = act_m or req_m or "unknown"
            outc = str(g.get("outcome") or "")
            ms_f = _safe_float(g.get("ms") if g.get("ms") is not None else g.get("elapsed_ms"))
            pm = per_model.setdefault(
                m,
                {"model": m, "ping_runs": 0, "ping_passes": 0, "quiz_runs": 0, "quiz_corr": 0, "quiz_poss": 0, "quiz_outcome": None, "quiz_score": None, "lat_ms": [], "tps": [], "server_errs": 0, "last_outcome": None},
            )
            pm["quiz_runs"] += 1
            if outc == "answered":
                pm["quiz_poss"] += 1
                if g.get("correct"):
                    pm["quiz_corr"] += 1
            pm["quiz_outcome"] = outc
            pm["last_outcome"] = outc
            if pm["quiz_poss"] > 0:
                pm["quiz_score"] = f"{pm['quiz_corr']}/{pm['quiz_poss']}"
            if outc != "HTTP_404":
                valid_attempts += 1
                if outc in ("timeout", "failed", "HTTP_503", "HTTP_502", "HTTP_504", "HTTP_429"):
                    congestion_errs += 1
                    pm["server_errs"] += 1
                if ms_f is not None and ms_f > 0:
                    all_lat_ms.append(ms_f)
                    pm["lat_ms"].append(ms_f)
            ot = _safe_int(g.get("output_tokens"))
            if ot >= 15 and ms_f is not None and ms_f > 0:
                rate = ot / (ms_f / 1000.0)
                tps_vals.append(rate)
                pm["tps"].append(rate)

        p50_ms = _percentile(all_lat_ms, 0.5)
        p95_ms = _percentile(all_lat_ms, 0.95)
        avg_tps = round(sum(tps_vals) / len(tps_vals), 1) if tps_vals else None

        # Congestion level estimation
        cong_level = None
        if valid_attempts > 0:
            err_rate = congestion_errs / valid_attempts
            if err_rate >= 0.4 or (p50_ms and p50_ms >= 30000):
                cong_level = "SEVERE"
            elif err_rate >= 0.15 or (p50_ms and p50_ms >= 10000):
                cong_level = "HIGH"
            elif err_rate > 0 or (p50_ms and p50_ms >= 3500):
                cong_level = "MODERATE"
            else:
                cong_level = "LOW"

        # Derive concise operational status
        # Transient shared-pool congestion (429/502/503/504/timeout/failed) or per-model quirks (400/404/token_limit/format
        # e.g. tool-only CDMs, retired model IDs, or prose replies during multi-model sweeps) do NOT make a verified free
        # account degraded — only account-level auth/payment/policy failures (401/402/403) do.
        transient_congestion = last_outcome in ("HTTP_429", "HTTP_502", "HTTP_503", "HTTP_504", "timeout", "failed")
        per_model_quirk = last_outcome in ("HTTP_400", "HTTP_404", "token_limit", "format")
        mk = str(meta.get("meter_kind") or "unknown")
        has_good = (passes > 0) or gp_answered
        if not is_keyless and not has_key:
            health = "no_key"
        elif last_outcome and str(last_outcome).startswith("HTTP_402"):
            health = "suspended"
        elif not is_keyless and cat_status in ("HTTP_401", "account_id_required"):
            health = "needs_setup"
        elif has_good and (
            last_outcome in ("pass", "answered")
            or transient_congestion
            or per_model_quirk
        ):
            health = "ready"
        elif has_good:
            health = "degraded"
        elif last_outcome and transient_congestion:
            health = "degraded"
        elif last_outcome:
            health = "blocked"
        elif is_keyless:
            health = "catalog_only" if (cat_status in ("catalog", "public_catalog") and model_count > 0) else "untested"
        elif model_count > 0:
            health = "catalog_only"
        else:
            health = "untested"

        live_meta = None
        if pid == "openrouter" and isinstance(openrouter_live, dict) and not openrouter_live.get("error"):
            live_meta = openrouter_live

        # Tailored endpoint-nature "Estimated Usage Left / Congestion" summary + next action
        auth_verified = (cat_status == "catalog") or (live_meta is not None) or (is_keyless and (has_good or cat_status == "public_catalog"))
        cap = meta.get("daily_req_cap")
        next_action = None
        if mk == "infinite_congestion":
            if health == "no_key":
                est_left = "INF (40 RPM; no key saved)"
                next_action = f"Run .\\FreePool.ps1 setup {pid}"
            else:
                lat_s = f"p50 {p50_ms/1000:.1f}s" if p50_ms else "no lat"
                est_left = f"INF (40 RPM) | CONG:{cong_level or 'UNK'} ({lat_s}, {congestion_errs}/{valid_attempts} err)"
        elif mk == "daily_requests_congestion":
            if health == "no_key":
                est_left = "no key saved (1,000/d funded, 50/d free tier)"
                next_action = f"Run .\\FreePool.ps1 setup {pid}"
            else:
                # OpenRouter gives 1,000 :free req/day on $10+ funded accounts (is_free_tier == False) and 50/day otherwise
                eff_cap = int(cap or 1000)
                if live_meta and live_meta.get("is_free_tier") is True:
                    eff_cap = 50
                rem_r = max(0, eff_cap - used_today)
                cap_note = "$0 cap" if (live_meta and live_meta.get("limit") == 0) else ("free-tier" if eff_cap == 50 else "funded-tier")
                est_left = f"~{rem_r:,}/d ({used_today} today, {cap_note}) | CONG:{cong_level or 'UNK'} ({congestion_errs}/{valid_attempts} 429/err, quant)"
        elif mk in ("per_model_rpd_tpd", "per_model_rpd"):
            if health == "no_key":
                est_left = f"~{int(cap or 1000):,}/d/model (no key saved)"
                next_action = f"Run .\\FreePool.ps1 setup {pid}"
            else:
                rem_r = max(0, int(cap or 1000) - used_today)
                spd_s = f" | {avg_tps:.0f} tok/s" if avg_tps else (f" | p50 {p50_ms}ms" if p50_ms else "")
                est_left = f"~{rem_r:,}/d/model ({used_today} today){spd_s}"
        elif mk == "daily_tokens":
            if health == "no_key":
                est_left = "daily free tok (no key saved)"
                next_action = f"Run .\\FreePool.ps1 setup {pid}"
            elif health == "suspended":
                est_left = f"0 — HTTP 402 ({model_count}m catalog; inference rejected)"
                next_action = "Check LongCat platform console — key returns HTTP 402_rate_limit on 2.5 & 2.6-Flash-Preview"
            else:
                auth_s = "auth OK" if auth_verified else "unverified"
                est_left = f"daily free tok ({auth_s}, {model_count}m; unprobed)"
                next_action = "Add probe ID & run approved synthetic ping (e.g. LongCat-2.6-Flash-Preview)"
        elif mk == "daily_neurons":
            cf_has_acct = _has_cloudflare_account_id(fp_dir)
            if health == "no_key":
                est_left = "10k neurons/d (no key saved)"
                next_action = f"Run .\\FreePool.ps1 setup {pid}"
            elif cf_has_acct and cat_status == "catalog" and model_count > 0:
                est_left = f"10k neurons/d ({model_count}m catalog; {used_today} today)"
                if passes == 0 and not gp_answered:
                    next_action = "Run approved synthetic probe on Cloudflare Workers AI"
            elif cf_has_acct:
                est_left = "10k neurons/d (account_id configured; run catalog)"
                next_action = "Run .\\FreePool.ps1 catalog cloudflare"
            else:
                est_left = "10k neurons/d (key saved; account_id needed)"
                next_action = "Set cloudflare-account-id.txt or CLOUDFLARE_ACCOUNT_ID, then run .\\FreePool.ps1 catalog cloudflare"
        elif mk == "daily_req_gated":
            if health == "no_key":
                est_left = "2k req/d (no key saved)"
                next_action = f"Run .\\FreePool.ps1 setup {pid}"
            else:
                est_left = f"2k req/d (auth catalog {model_count}m; inference HTTP 403)"
                next_action = "Inference blocked by HTTP 403 (region/identity gate) — keep excluded"
        elif mk == "monthly_calls":
            if not has_key:
                est_left = "1,000 calls/mo (no key saved)"
                next_action = f"Run .\\FreePool.ps1 setup {pid}"
            else:
                mcap = int(meta.get("monthly_req_cap") or 1000)
                mleft = max(0, mcap - used_month)
                est_left = f"~{mleft:,}/mo ({used_month} this mo, 20 RPM)"
                if congestion_errs > 0:
                    lat_s = f"p50 {p50_ms/1000:.1f}s" if p50_ms else "no lat"
                    est_left += f" | CONG:{cong_level or 'UNK'} ({lat_s}, {congestion_errs}/{valid_attempts} err)"
                if health in ("catalog_only", "untested"):
                    next_action = f"Run approved synthetic probe on {meta['label']}"
        elif mk == "concurrency_rpm":
            if health == "no_key":
                est_left = f"no key saved ({meta['doc_limit'][:40]})"
                next_action = f"Run .\\FreePool.ps1 setup {pid}"
            elif pid != "zai":
                if health == "ready":
                    est_left = f"free lane ({model_count}m; {used_today} today)"
                    if congestion_errs > 0:
                        lat_s = f"p50 {p50_ms/1000:.1f}s" if p50_ms else "no lat"
                        est_left += f" | CONG:{cong_level or 'UNK'} ({lat_s}, {congestion_errs}/{valid_attempts} err)"
                elif health in ("suspended", "blocked", "degraded"):
                    lat_s = f"p50 {p50_ms/1000:.1f}s" if p50_ms else "no lat"
                    est_left = f"free lane ({model_count}m; {last_outcome or health})"
                    if congestion_errs > 0:
                        est_left += f" | CONG:{cong_level or 'UNK'} ({lat_s}, {congestion_errs}/{valid_attempts} err)"
                    next_action = f"Check {meta['label']} status (last outcome: {last_outcome or health})"
                elif cat_status == "catalog" and model_count > 0:
                    est_left = f"free lane (auth catalog {model_count}m; unprobed)"
                    next_action = f"Run approved synthetic probe on {meta['label']}"
                else:
                    est_left = "free lane (key saved; run catalog)"
                    next_action = f"Run .\\FreePool.ps1 catalog {pid}"
            elif health == "ready":
                lat_s = f"p50 {p50_ms}ms" if p50_ms else "ok"
                est_left = f"INF free Flash (1-conc; {used_today} today) | CONG:{cong_level or 'LOW'} ({lat_s})"
            else:
                est_left = f"free flash tier (auth catalog {model_count}m; HTTP 429)"
                next_action = "Retry glm-4.7-flash / glm-4.5-flash (free 1-conc models; glm-5.3-flash is paid)"
        elif mk == "keyless_congestion":
            est_left = f"keyless ({model_count}m; {used_today} today)"
            if congestion_errs > 0:
                lat_s = f"p50 {p50_ms/1000:.1f}s" if p50_ms else "no lat"
                est_left += f" | CONG:{cong_level or 'UNK'} ({lat_s}, {congestion_errs}/{valid_attempts} err)"
            if health in ("catalog_only", "untested"):
                next_action = f"Run approved synthetic probe on {meta['label']} (no key needed)"
        elif health == "no_key":
            est_left = f"no key saved ({meta['doc_limit'][:40]})"
            next_action = f"Run .\\FreePool.ps1 setup {pid}"
        else:
            est_left = f"{meta['doc_limit']}"

        free_rotation = None
        if pid == "openrouter":
            raw_zpc = cd.get("zero_price_candidates")
            free_candidates = sorted(set(str(x) for x in (raw_zpc if isinstance(raw_zpc, list) else []) if x))
            if cat_path.exists() or free_candidates:
                tested_models = set(per_model.keys())
                for ev in runs:
                    rm = str(ev.get("model") or "").strip()
                    if rm and ev.get("outcome") != "skipped":
                        tested_models.add(rm)
                for ev in quizzes:
                    rm = str(ev.get("requested") or "").strip()
                    if rm and ev.get("outcome") != "skipped":
                        tested_models.add(rm)
                for ev in gp_runs:
                    rm = str(ev.get("requested") or "").strip()
                    if rm and ev.get("outcome") != "skipped":
                        tested_models.add(rm)
                aliases_skipped = [m for m in free_candidates if _is_openrouter_rolling_alias(m)]
                alias_set = set(aliases_skipped)
                evaluable = [m for m in free_candidates if m not in alias_set]
                untested = [m for m in evaluable if m not in tested_models]
                tested_count = len(evaluable) - len(untested)
                cat_dt = parse_dt(cat_utc)
                catalog_age_h = round(max(0.0, (now - cat_dt).total_seconds() / 3600.0), 1) if cat_dt else None
                rot_diff = cd.get("rotation_diff")
                if not isinstance(rot_diff, dict):
                    rot_diff = {}
                free_rotation = {
                    "current": free_candidates,
                    "current_count": len(free_candidates),
                    "tested_count": tested_count,
                    "untested": untested,
                    "aliases_skipped": aliases_skipped,
                    "added": list(rot_diff.get("added") or []),
                    "removed": list(rot_diff.get("removed") or []),
                    "catalog_age_h": catalog_age_h,
                }
                if untested and health in ("ready", "catalog_only", "untested") and next_action is None:
                    next_action = f"Review {len(untested)} untested OpenRouter :free model(s) before routing"

        models_out = []
        for pm in sorted(per_model.values(), key=lambda x: (-x["ping_passes"], x["model"])):
            models_out.append(
                {
                    "model": pm["model"],
                    "ping_runs": pm["ping_runs"],
                    "ping_passes": pm["ping_passes"],
                    "quiz_runs": pm["quiz_runs"],
                    "quiz_outcome": pm["quiz_outcome"],
                    "quiz_score": pm["quiz_score"],
                    "p50_ms": _percentile(pm["lat_ms"], 0.5),
                    "tok_per_s": round(sum(pm["tps"]) / len(pm["tps"]), 1) if pm["tps"] else None,
                    "server_errs": pm["server_errs"],
                    "last_outcome": pm["last_outcome"],
                }
            )

        entries.append(
            {
                "id": pid,
                "title": meta["label"],
                "url": meta["url"],
                "meter_kind": mk,
                "est_usage_left": est_left,
                "used_today": used_today,
                "used_month": used_month,
                "daily_req_cap": cap,
                "congestion_level": cong_level,
                "congestion_errs": congestion_errs,
                "valid_attempts": valid_attempts,
                "p50_ms": p50_ms,
                "p95_ms": p95_ms,
                "avg_tok_per_s": avg_tps,
                "has_key": has_key,
                "key_saved": key_saved,
                "keyless": is_keyless,
                "auth_mode": auth_mode,
                "auth_verified": auth_verified,
                "health": health,
                "catalog_status": cat_status,
                "model_count": model_count,
                "free_model_count": free_count,
                "catalog_utc": cat_utc,
                "catalog_sample": catalog_sample,
                "free_rotation": free_rotation,
                "next_action": next_action,
                "doc_limit": meta["doc_limit"],
                "ping_runs": len(runs),
                "ping_passes": passes,
                "quiz_runs": len(quizzes) + len(gp_runs),
                "last_outcome": last_outcome,
                "last_ms": last_ms,
                "last_utc": last_utc,
                "tokens_in": tok_in,
                "tokens_out": tok_out,
                "live_key": live_meta,
                "models": models_out,
            }
        )

    order_rank = {"ready": 0, "degraded": 1, "catalog_only": 2, "untested": 3, "blocked": 4, "needs_setup": 5, "suspended": 6, "no_key": 7}
    entries.sort(key=lambda e: (order_rank.get(e["health"], 9), e["id"]))
    return entries


def _scorecard_badges(path: Path) -> dict[tuple[str, str], tuple[str, float]]:
    try:
        card = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return {}
    badges = {}
    if not isinstance(card, dict):
        return badges
    for route, entry in card.items():
        if not isinstance(entry, dict):
            continue
        provider, _, model = route.partition("/")
        provider, model = entry.get("provider", provider), entry.get("model", model)
        grade, cap = entry.get("tier"), entry.get("capability_pct")
        if (not isinstance(provider, str) or not isinstance(model, str) or not model
                or grade not in ("S", "A", "B", "C", "Drop") or type(cap) not in (int, float) or not 0 <= cap <= 100):
            continue
        pool = "local-main" if provider == "local-llama-swap" else provider.removesuffix("-free")
        badges[pool, model] = (grade, float(cap))
    return badges


def build_model_performance(
    history_db: Path,
    fp_dir: Path,
    calibrations: dict[str, list[dict[str, Any]]],
    eval_jsonl_file: Path | None = None,
    teammates_db: Path | None = None, *, run_rows=None, scorecard_file: Path | None = None,
) -> list[dict[str, Any]]:
    """Aggregate per-model performance across Paid, FreePool, and Local from all local ledgers."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}

    def tier_of(prov: str) -> str:
        if prov in ("agy", "openai-codex", "google-ai-ultra", "anthropic"):
            return "paid"
        if prov.startswith("local"):
            return "local"
        return "free"

    def pool_of(prov: str, model: str) -> str:
        ml = model.lower()
        if prov == "agy":
            return "agy:Claude and GPT models" if any(k in ml for k in ("claude", "opus", "sonnet", "gpt")) else "agy:Gemini Models"
        return prov

    def slot(prov: str, model: str) -> dict[str, Any]:
        return by_key.setdefault(
            (prov, model),
            {
                "provider": prov,
                "model": model,
                "tier": tier_of(prov),
                "pool": pool_of(prov, model),
                "work_acc": 0,
                "work_metered_acc": 0,
                "work_part": 0,
                "work_rej": 0,
                "work_blk": 0,
                "major_corr": 0,
                "checked": 0,
                "work_tok": 0,
                "work_acc_tok": 0,
                "work_out": 0,
                "work_ms": [],
                "roles": set(),
                "tasks": [],
                "quiz_runs": 0,
                "quiz_ans": 0,
                "quiz_tlim": 0,
                "quiz_err": 0,
                "quiz_corr": 0,
                "quiz_poss": 0,
                "quiz_ms": [],
                "quiz_tps": [],
                "ping_runs": 0,
                "ping_pass": 0,
                "ping_ms": [],
                "ping_last": None,
                "server_errs": 0,
            },
        )

    if run_rows is None:
        run_rows = _run_rows(teammates_db)
    for row in run_rows or ():
        route, tier = _route(row)
        s = slot(route, row['model'] or 'unknown')
        s['tier'] = tier
        if row['teammate']:
            s['roles'].add(row['teammate'])
        total = _safe_int(row['tokens_total'])
        s['work_tok'] += total
        s['work_out'] += _safe_int(row['tokens_output'])
        if row['status'] == 'succeeded':
            s['work_acc'] += 1
            s['work_metered_acc'] += int(total > 0)
            s['work_acc_tok'] += total
        elif row['status'] == 'failed':
            s['work_rej' if row['kanban_outcome'] == 'rejected' else 'work_blk'] += 1
        _, duration = _timing(row)
        if duration:
            s['work_ms'].append(duration * 1000)

    if history_db.exists():
        try:
            src = sqlite3.connect(f"file:{history_db}?mode=ro", uri=True)
            for row in src.execute(
                """
                SELECT kind, provider, requested, actual, task, outcome, role, verification, correction,
                       difficulty, correct, possible, elapsed_ms, input_tokens, output_tokens, total_tokens
                FROM events
                """
            ).fetchall():
                kind, prov, req, act, task, outc, role, verif, corr, diff, qcorr, qposs, ms, inp, out, tot = row
                prov_s = str(prov)
                if prov_s in _REMOVED_PAYG_PROVIDERS:
                    continue
                act_s = str(act).strip() if act else ""
                model_name = act_s if (kind == "quiz" and act_s) else str(req)
                s = slot(prov_s, model_name)
                if kind == "work":
                    if outc == "accepted":
                        s["work_acc"] += 1
                    elif outc == "partial":
                        s["work_part"] += 1
                    elif outc == "rejected":
                        s["work_rej"] += 1
                    elif outc == "blocked":
                        s["work_blk"] += 1
                    if corr == "major":
                        s["major_corr"] += 1
                    if verif in ("independent_test", "reproduced"):
                        s["checked"] += 1
                    if role:
                        s["roles"].add(str(role))
                    tt = int(tot or 0) or (int(inp or 0) + int(out or 0))
                    s["work_tok"] += tt
                    if outc == "accepted" and tt > 0:
                        s["work_metered_acc"] += 1
                        s["work_acc_tok"] += tt
                    s["work_out"] += int(out or 0)
                    if ms and int(ms) > 0:
                        s["work_ms"].append(float(ms))
                    s["tasks"].append({"task": task, "role": role, "outcome": outc, "verif": verif, "corr": corr, "diff": diff, "tokens": tt or None, "ms": ms})
                elif kind == "quiz":
                    s["quiz_runs"] += 1
                    if outc == "answered":
                        s["quiz_ans"] += 1
                        s["quiz_corr"] += int(qcorr or 0)
                        s["quiz_poss"] += int(qposs or 0)
                    elif outc == "token_limit":
                        s["quiz_tlim"] += 1
                    else:
                        s["quiz_err"] += 1
                        if outc in ("timeout", "failed", "HTTP_503", "HTTP_502", "HTTP_504", "HTTP_429"):
                            s["server_errs"] += 1
                    if ms and int(ms) > 0:
                        s["quiz_ms"].append(float(ms))
                        if out and int(out) >= 15:
                            s["quiz_tps"].append(int(out) / (float(ms) / 1000.0))
                elif kind == "ping":
                    s["ping_runs"] += 1
                    if outc == "pass":
                        s["ping_pass"] += 1
                    elif outc in ("timeout", "failed", "HTTP_503", "HTTP_502", "HTTP_504", "HTTP_429"):
                        s["server_errs"] += 1
                    s["ping_last"] = outc
                    if ms and int(ms) > 0:
                        s["ping_ms"].append(float(ms))

            # Add journal-only blocked assignments
            for sp_s, dc_s in src.execute("SELECT spec, decision FROM assignments").fetchall():
                try:
                    sp = json.loads(sp_s) if sp_s else {}
                    dc = json.loads(dc_s) if dc_s else {}
                except ValueError:
                    continue
                if dc.get("verdict") == "blocked" and sp.get("provider") and sp.get("requested"):
                    sp_prov = str(sp["provider"])
                    if sp_prov in _REMOVED_PAYG_PROVIDERS:
                        continue
                    s = slot(sp_prov, str(sp["requested"]))
                    s["work_blk"] += 1
                    if sp.get("role"):
                        s["roles"].add(str(sp["role"]))
            src.close()
        except sqlite3.Error:
            pass

    for g in _read_eval_jsonl_rows(eval_jsonl_file):
        prov = str(g.get("provider") or "")
        req = str(g.get("requested") or "").strip()
        act = str(g.get("actual") or "").strip()
        m = act or req
        if not prov or not m or prov in _REMOVED_PAYG_PROVIDERS:
            continue
        if prov != "local-main" and prov not in FREEPOOL_META and (prov, m) not in by_key and (prov, req) not in by_key:
            continue
        outc = str(g.get("outcome") or "")
        ms_f = _safe_float(g.get("ms") if g.get("ms") is not None else g.get("elapsed_ms"))
        out = _safe_int(g.get("output_tokens"))
        s = slot(prov, m)
        s["quiz_runs"] += 1
        if outc == "answered":
            s["quiz_ans"] += 1
            s["quiz_corr"] += 1 if g.get("correct") else 0
            s["quiz_poss"] += 1
        elif outc == "token_limit":
            s["quiz_tlim"] += 1
        else:
            s["quiz_err"] += 1
            if outc in ("timeout", "failed", "HTTP_503", "HTTP_502", "HTTP_504", "HTTP_429"):
                s["server_errs"] += 1
        if ms_f is not None and ms_f > 0:
            s["quiz_ms"].append(ms_f)
            if out >= 15:
                s["quiz_tps"].append(out / (ms_f / 1000.0))

    # Build quick calibration lookup by (pool, model_family)
    cal_lookup: dict[tuple[str, str], dict[str, Any]] = {}
    for pool, items in calibrations.items():
        for it in items:
            cal_lookup[(pool, it["model"])] = it["windows"]

    data_dir = eval_jsonl_file.parent if eval_jsonl_file else history_db.parent
    badges = _scorecard_badges(scorecard_file or data_dir / "evals/scorecard.json")
    out_rows: list[dict[str, Any]] = []
    for s in by_key.values():
        grade, cap = badges.get((s["provider"], s["model"]), (None, None))
        graded = s["work_acc"] + s["work_part"] + s["work_rej"]
        acc_rate = round((s["work_acc"] / graded) * 100.0, 1) if graded > 0 else None
        all_ms = s["work_ms"] + s["quiz_ms"] + s["ping_ms"]
        p50 = _percentile(all_ms, 0.5)
        tps_list = list(s["quiz_tps"])
        if s["work_out"] > 0 and s["work_ms"]:
            tps_list.append(s["work_out"] / (sum(s["work_ms"]) / 1000.0))
        avg_tps = round(sum(tps_list) / len(tps_list), 1) if tps_list else None
        avg_tok_acc = int(round(s["work_acc_tok"] / s["work_metered_acc"])) if (s["work_metered_acc"] > 0 and s["work_acc_tok"] > 0) else None

        # Est. accepted tasks per 1% weekly quota if calibrated
        fam = model_family(s["model"], s["pool"])
        wcal = cal_lookup.get((s["pool"], fam))
        acc_per_1pct_wk = None
        if avg_tok_acc and wcal and "weekly" in wcal:
            t1 = float(wcal["weekly"].get("tot_per_1pct") or 0)
            if t1 > 0:
                acc_per_1pct_wk = round(t1 / avg_tok_acc, 1)

        out_rows.append(
            {
                "provider": s["provider"],
                "model": s["model"],
                "tier": s["tier"],
                "pool": s["pool"],
                "eval_tier": grade,
                "eval_cap_pct": cap,
                "roles": sorted(s["roles"]),
                "work": {
                    "accepted": s["work_acc"],
                    "partial": s["work_part"],
                    "rejected": s["work_rej"],
                    "blocked": s["work_blk"],
                    "major_corr": s["major_corr"],
                    "checked": s["checked"],
                    "accept_rate": acc_rate,
                    "avg_tok_per_accept": avg_tok_acc,
                    "est_accepts_per_1pct_wk": acc_per_1pct_wk,
                },
                "quiz": {
                    "runs": s["quiz_runs"],
                    "answered": s["quiz_ans"],
                    "token_limit": s["quiz_tlim"],
                    "errors": s["quiz_err"],
                    "correct": s["quiz_corr"],
                    "possible": s["quiz_poss"],
                },
                "ping": {
                    "runs": s["ping_runs"],
                    "passes": s["ping_pass"],
                    "last": s["ping_last"],
                },
                "p50_ms": p50,
                "tok_per_s": avg_tps,
                "server_errs": s["server_errs"],
                "tasks": s["tasks"][-8:],
            }
        )

    tier_rank = {"paid": 0, "free": 1, "local": 2}
    out_rows.sort(
        key=lambda r: (
            tier_rank.get(r["tier"], 9),
            -(r["work"]["accepted"] * 10 + r["work"]["partial"] * 3 + r["quiz"]["answered"] * 2 + r["ping"]["passes"]),
            r["provider"],
            r["model"],
        )
    )
    return out_rows


def load_local_hosts_config(config_path: Path | None) -> dict[str, Any]:
    """Load optional user local-hosts.json config, falling back to generic localhost defaults."""
    default_cfg: dict[str, Any] = {
        "ollama_url": "http://127.0.0.1:11434",
        "local_servers": [
            {
                "id": "local-server",
                "title": "Local OpenAI / Vulkan Server",
                "ports": [5001, 8080],
                "gguf_dir": "",
                "eval_pool": "local-main",
            }
        ],
        "passive_workers": [],
        "llama_swap": None,
        "bifrost": None,
    }
    if not config_path or not config_path.exists():
        return default_cfg
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return default_cfg
        ollama_raw = raw["ollama_url"] if "ollama_url" in raw else default_cfg["ollama_url"]
        return {
            "ollama_url": str(ollama_raw or "").strip().rstrip("/"),
            "local_servers": list(raw.get("local_servers") or []),
            "passive_workers": list(raw.get("passive_workers") or []),
            "llama_swap": raw.get("llama_swap") if isinstance(raw.get("llama_swap"), dict) else None,
            "bifrost": raw.get("bifrost") if isinstance(raw.get("bifrost"), dict) else None,
        }
    except (OSError, ValueError):
        return default_cfg


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _local_origin(url):
    match = re.fullmatch(r"http://(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?/?", str(url), re.I | re.ASCII)
    if not match or not 0 < int(match[2] or 80) <= 65535:
        return ""
    return str(url).lower().rstrip("/").replace("localhost", "127.0.0.1")


def _local_get(url, headers, timeout):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(urllib.request.Request(url, headers=headers), timeout=timeout)


def _swap_snapshot(url, key):
    headers = {"Authorization": "Bearer " + key}
    deadline = time.monotonic() + 0.8
    with _local_get(url + "/running", headers, 0.8) as response:
        running = json.load(response)["running"]
    with _local_get(url + "/api/events", headers, max(.001, deadline - time.monotonic())) as events:
        while time.monotonic() < deadline:
            line = events.readline(65536)
            if not line:
                break
            if line.startswith(b"data:"):
                event = json.loads(line[5:])
                if event.get("type") == "pauseChanged":
                    state = event["data"]
                    if isinstance(state, str):
                        state = json.loads(state)
                    registered = []
                    remaining = deadline - time.monotonic()
                    if not state['paused'] and remaining > 0:
                        try:
                            with _local_get(url + '/v1/models', headers, remaining) as models:
                                registered = [m['id'] for m in json.load(models)['data'] if isinstance(m, dict) and m.get('id')]
                        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                            registered = []
                    return dict(online=True, running=running, paused=state['paused'],
                                paused_models=state.get('models'), registered_models=registered)
    raise TimeoutError("Missing pause snapshot")


def read_llama_swap_status(cfg_entry, live_data=None, *, no_network=False, configured_models=None):
    if cfg_entry is None and live_data is None:
        return None
    cfg = cfg_entry or {}
    live = live_data or {}
    url = _local_origin(cfg.get("url") or live.get("url"))
    result: dict[str, Any] = dict(id="local-llama-swap", title=cfg.get("title") or live.get("title") or "llama-swap",
                  url=url, loaded_models=[], registered_models=[], configured_models=configured_models or [], status="offline", detail="offline")
    if live_data is None:
        if no_network:
            return dict(result, status="unchecked", detail="not checked")
        if not url:
            return result
        key = os.environ.get("MAIN_SWAP_KEY")
        if not key:
            return dict(result, status="auth_required", detail="configured (run via usage_dashboard.ps1 or set MAIN_SWAP_KEY)")
        try:
            live = _swap_snapshot(url, key)
        except Exception:
            return result  # Never forward server messages or request details.
    if not live.get("online"):
        return result
    if isinstance(live.get('registered_models'), list):
        result['registered_models'] = [name for name in live['registered_models'] if isinstance(name, str) and name]
    labels = []
    running = live.get("running") or []
    if not isinstance(running, list):
        return result
    for model in running:
        if isinstance(model, str):
            model = {"model": model}
        if not isinstance(model, dict):
            continue
        name = model.get("model") or model.get("id") or model.get("name")
        if not isinstance(name, str):
            continue
        result["loaded_models"].append(name)
        ttl = model.get("ttl") if model.get("ttl") is not None else model.get("ttl_seconds")
        seconds = _safe_float(str(ttl).rstrip("s"))
        labels.append(name + (f" (TTL {seconds:g}s)" if seconds is not None else ""))
    if live.get("paused"):
        paused = live.get("paused_models") or live.get("models") or []
        if isinstance(paused, dict):
            paused = [name for name, locked in paused.items() if locked]
        names = ", ".join(labels or ([name for name in paused if isinstance(name, str)] if isinstance(paused, list) else []))
        return dict(result, status="paused", detail="PAUSED (503 lock active)" + (": " + names if names else ""))
    count = len(result['registered_models'] or result['configured_models'])
    if labels:
        if result['registered_models']:
            return dict(result, status='loaded', detail=f"LOADED: {', '.join(labels)} [{len(labels)}/{count}]")
        if count:
            fraction = f"{len(labels)}/{count}"
            name, _, ttl = labels[0].partition(" (TTL ")
            labels[0] = f"{name} ({fraction}, TTL {ttl}" if ttl else f"{name} ({fraction})"
        return dict(result, status="loaded", detail="LOADED: " + ", ".join(labels))
    return dict(result, status="idle", detail=f"idle (0/{count} loaded)" if count else "idle (0 loaded)")


_GATEWAY_FIELDS = {"success": "success", "provider_rate_limited_429": "provider_429",
                   "policy_rate_limited_429": "policy_429", "other_errors": "other_errors",
                   "input_tokens": "input_tokens", "output_tokens": "output_tokens"}


def _gateway_rollup(metrics):
    totals = dict.fromkeys(_GATEWAY_FIELDS, 0)
    totals.update(providers_count=len(metrics), keys_up=0)
    providers = []
    for provider, models in sorted(metrics.items()):
        # The parser repeats provider key health on every model and drops sample counts.
        rows = list(models.values())
        keys = max((row.get("keys_up") or 0 for row in rows), default=0)
        totals["keys_up"] += keys
        latency = [row["avg_upstream_latency_ms"] for row in rows if row.get("avg_upstream_latency_ms") is not None]
        item: dict[str, Any] = dict(provider=provider, models=sorted(filter(None, models)), keys_up=keys,
                    avg_upstream_latency_ms=sum(latency) / len(latency) if latency else None)
        for field, alias in _GATEWAY_FIELDS.items():
            item[alias] = sum(int(row.get(field, 0)) for row in rows)
            totals[field] += item[alias]
        providers.append(item)
    return totals, providers


def read_bifrost_gateway(cfg_entry, live_data=None, *, no_network=False):
    if cfg_entry is None and live_data is None:
        return None
    cfg = cfg_entry or {}
    wrapped = isinstance((live_data or {}).get("online"), bool)
    meta = (live_data or {}) if wrapped else {}
    url = _local_origin(cfg.get("url") or meta.get("url"))
    result = dict(id="bifrost", title=cfg.get("title") or meta.get("title") or "Bifrost Gateway",
                  url=url, status="offline", detail="offline", totals=_gateway_rollup({})[0], providers=[])
    try:
        if live_data is None:
            if no_network:
                return dict(result, status="unchecked", detail="not checked")
            if not url:
                return result
            token = os.environ.get("BIFROST_SETUP_TOKEN")
            if not token:
                return dict(result, status="auth_required", detail="configured (run via usage_dashboard.ps1 or set BIFROST_SETUP_TOKEN)")
            with _local_get(url + "/metrics", {"X-Bifrost-Setup-Token": token}, 1.0) as response:
                metrics = parse_prometheus_metrics(response.read().decode("utf-8"))
        elif wrapped:
            if not meta["online"]:
                if meta.get('error') == 'auth_required':
                    return dict(result, status='auth_required', detail='dashboard login required')
                return result
            metrics = meta["metrics"]
        else:
            metrics = live_data
        totals, providers = _gateway_rollup(metrics)
    except Exception:
        return result
    detail = "online (0 requests)"
    if any(totals[k] for k in ("success", "provider_rate_limited_429", "policy_rate_limited_429", "other_errors")):
        detail = (f"online ({totals['success']} ok, {totals['provider_rate_limited_429']} prov-429, "
                  f"{totals['policy_rate_limited_429']} pol-429, {totals['other_errors']} err, "
                  f"{totals['input_tokens'] + totals['output_tokens']} tok)")
    return dict(result, status="online", totals=totals, providers=providers, detail=detail)


def read_local_endpoints(
    local_hosts_config: Path | None,
    eval_summary: dict[str, Any],
    *, no_network: bool = False, llama_swap_live=None, config=None, configured_models=None,
) -> list[dict[str, Any]]:
    cfg = config or load_local_hosts_config(local_hosts_config)
    local_list: list[dict[str, Any]] = []

    # 1. Ollama passive localhost check
    ollama_url = cfg["ollama_url"]
    ollama_up = False
    ollama_loaded: list[str] = []
    ollama_installed = 0
    if ollama_url:
        if not no_network:
            try:
                with urllib.request.urlopen(f"{ollama_url}/api/ps", timeout=0.6) as r:
                    d = json.loads(r.read().decode("utf-8"))
                    ollama_up = True
                    ollama_loaded = [str(m.get("name") or "") for m in (d.get("models") or [])]
                with urllib.request.urlopen(f"{ollama_url}/api/tags", timeout=0.6) as r:
                    d2 = json.loads(r.read().decode("utf-8"))
                    ollama_installed = len(d2.get("models") or [])
            except Exception:
                pass
        host_label = ollama_url.replace("http://", "").replace("https://", "")
        local_list.append(
            {
                "id": "local-ollama",
                "title": f"Ollama (Local {host_label})",
                "status": "unchecked" if no_network else "listening" if ollama_up else "idle",
                "loaded_models": ollama_loaded,
                "installed_models": ollama_installed,
                "detail": (
                    f"VRAM loaded: {', '.join(ollama_loaded)}"
                    if ollama_loaded
                    else f"service up, 0 loaded in VRAM ({ollama_installed} pulled)"
                    if ollama_up
                    else "not checked" if no_network else "service not listening"
                ),
            }
        )

    # 2. Local OpenAI-compatible / Vulkan / llama-server passive port checks
    for srv in cfg.get("local_servers") or []:
        if not isinstance(srv, dict):
            continue
        ports = [int(p) for p in (srv.get("ports") or [5001, 8080]) if isinstance(p, (int, float, str)) and str(p).isdigit()]
        open_port = None
        for port in ([] if no_network else ports):
            s = socket.socket()
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                open_port = port
                s.close()
                break
            s.close()
        gdir_raw = str(srv.get("gguf_dir") or "").strip()
        gdir = Path(os.path.expandvars(os.path.expanduser(gdir_raw))) if gdir_raw else None
        ggufs = [p.name for p in gdir.glob("*.gguf")] if (gdir and gdir.exists()) else []
        epool = str(srv.get("eval_pool") or "local-main")
        eval_srv = eval_summary["by_pool"].get(epool) or {}
        if no_network:
            det = f"not checked ({len(ggufs)} GGUFs)"
        elif open_port:
            det = f"server listening :{open_port}" + (f" ({len(ggufs)} local GGUFs)" if ggufs else "")
        elif ggufs and gdir:
            det = f"idle ({len(ggufs)} GGUFs in {gdir.name})"
        else:
            port_s = "/".join(f":{p}" for p in ports)
            det = f"idle (ports {port_s})" if port_s else "idle"
        local_list.append(
            {
                "id": str(srv.get("id") or "local-server"),
                "title": str(srv.get("title") or "Local Inference Server"),
                "status": "unchecked" if no_network else "listening" if open_port else "idle",
                "port": open_port,
                "gguf_count": len(ggufs),
                "ggufs": ggufs[:8],
                "evals": eval_srv,
                "detail": det,
            }
        )

    # 3. Optional passive LAN / SSH workers (ledger-only — never SSHed during poll!)
    for wk in cfg.get("passive_workers") or []:
        if not isinstance(wk, dict):
            continue
        epool = str(wk.get("eval_pool") or "local-remote")
        eval_rem = eval_summary["by_pool"].get(epool) or {}
        local_list.append(
            {
                "id": str(wk.get("id") or "local-remote"),
                "title": str(wk.get("title") or "Remote Worker (LAN)"),
                "status": "passive",
                "evals": eval_rem,
                "detail": str(wk.get("detail") or "shared worker (passive; never auto-probed)"),
            }
        )
    swap = read_llama_swap_status(cfg["llama_swap"], llama_swap_live, no_network=no_network,
                                  configured_models=configured_models)
    if swap:
        local_list.append(swap)
    return local_list


def build_subscription_rollups(matrix_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate weekly-normalized capacity by billing subscription (1 representative model per pool, no double-counting)."""
    # Group distinct pools under each paid subscription bill
    sub_defs: list[dict[str, Any]] = [
        {
            "id": "google_ultra",
            "title": "Google AI Ultra (1 bill)",
            "pools": ["agy:Gemini Models", "agy:Claude and GPT models", "google-ai-ultra"],
            "prefer_models": {
                "agy:Gemini Models": ["gemini-4-neon", "gemini-helium"],
                "agy:Claude and GPT models": ["claude-sonnet-5-5", "claude-opus-5-5"],
                "google-ai-ultra": ["gemini-4-neon"],
            },
        },
        {
            "id": "openai_plus",
            "title": "ChatGPT Plus / Codex (1 bill)",
            "pools": ["openai-codex"],
            "prefer_models": {
                "openai-codex": ["gpt-6.3-astra", "codex-session"],
            },
        },
        {
            "id": "anthropic_oauth",
            "title": "Claude OAuth (1 bill)",
            "pools": ["anthropic"],
            "prefer_models": {
                "anthropic": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"],
            },
        },
    ]

    by_pool: dict[str, list[dict[str, Any]]] = {}
    for r in matrix_rows:
        if r.get("weekly_norm"):
            by_pool.setdefault(r["pool"], []).append(r)

    def pick_rep(pool: str, prefs: list[str]) -> dict[str, Any] | None:
        cands = by_pool.get(pool) or []
        if not cands:
            return None
        for pmod in prefs:
            for c in cands:
                if c["model"] == pmod:
                    return c
        return cands[0]

    rollups: list[dict[str, Any]] = []
    for sd in sub_defs:
        cap = {"tot": 0, "eq": 0, "io": 0, "out": 0}
        usable = {"tot": 0, "eq": 0, "io": 0, "out": 0}
        parts: list[str] = []
        for pool in sd["pools"]:
            rep = pick_rep(pool, sd["prefer_models"].get(pool, []))
            if not rep or not rep.get("weekly_norm"):
                continue
            wn = rep["weekly_norm"]
            for k in ("tot", "eq", "io", "out"):
                cap[k] += int(wn.get(f"cap_wk_{k}") or 0)
            un = (rep.get("remaining_est") or {}).get("usable_now")
            if un:
                for k in ("tot", "eq", "io", "out"):
                    val = int(un.get(k) or 0)
                    # Subdivide monthly usable remaining too? Keep actual usable_now as total immediately usable
                    usable[k] += val
            tag = pool.replace("agy:Gemini Models", "agy:Gem").replace("agy:Claude and GPT models", "agy:Cla").replace("google-ai-ultra", "Ultra(mo/4.35)").replace("openai-codex", "Codex")
            parts.append(f"{tag}:{rep['model']}")
        if not parts:
            continue
        rollups.append(
            {
                "id": sd["id"],
                "title": sd["title"],
                "components": parts,
                "cap_wk": cap,
                "usable_now": usable,
            }
        )

    # Compute relative ratios vs ChatGPT Plus (openai_plus) baseline if present
    plus = next((r for r in rollups if r["id"] == "openai_plus"), None)
    if plus:
        for r in rollups:
            ratios = {}
            for k in ("tot", "eq", "io", "out"):
                denom = plus["cap_wk"].get(k) or 0
                ratios[k] = round(r["cap_wk"][k] / denom, 2) if denom > 0 else None
            r["ratio_vs_plus"] = ratios
    return rollups


def _virtual_limits(virtual_keys):
    keys = {}
    for name, vk in virtual_keys.items():
        if name not in ("local-only", "free-cloud"):
            continue
        limits = keys[name] = {}
        if type(vk.get("request_max_limit")) is int:
            limits["request_max_limit"] = vk["request_max_limit"]
        if re.fullmatch(r"(?:\d+[smhd])+", str(vk.get("request_reset_duration"))):
            limits["request_reset_duration"] = vk["request_reset_duration"]
    return keys


def read_bifrost_spec_summary(spec_path: Path | None) -> dict[str, Any] | None:
    if not spec_path or spec_path.suffix.lower() != ".json":
        return None
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        local, free, ids = [], [], set()
        for name, item in spec["providers"].items():
            if item.get("tier") == "local":
                local.append(name)
            elif item.get("tier") in ("free-cloud", "free"):
                free.append(name)
                source = (item.get("api_key_source") or {}).get("freepool_dpapi")
                for pool_id in (source, item.get("freepool_id")):
                    if isinstance(pool_id, str) and re.fullmatch("[a-z0-9-]+", pool_id):
                        ids.add(pool_id)
        summary = dict(local_providers=local, free_providers=free, freepool_ids=sorted(ids),
                       virtual_keys=_virtual_limits(spec.get("virtual_keys", {})))
        if "routing_aliases" in spec:
            allowed = {p + "/" + m for p in free for m in spec["providers"][p].get("allowed_models", [])}
            aliases = {}
            for name, rule in sorted(spec["routing_aliases"].items(), key=lambda pair: (pair[1]["priority"], pair[0])):
                chain = [rule["primary"], *rule.get("fallbacks", [])]
                if (rule.get("virtual_key") == "free-cloud" and re.fullmatch("free-[a-z0-9-]{0,59}", name)
                        and all(route in allowed for route in chain)):
                    aliases[name] = chain
            summary["free_aliases"] = aliases
        return summary
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def read_llama_swap_models(config_path: Path | None) -> list[str]:
    if not config_path:
        return []
    models = []
    inside = False
    try:
        with config_path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if not line[0].isspace():
                    if inside:
                        break
                    inside = bool(re.fullmatch(r"models:\s*(?:#.*)?", line.rstrip()))
                elif inside and (match := re.match(r"^  ([A-Za-z0-9._-]+):\s*(?:#.*)?$", line)):
                    models.append(match[1])
    except (OSError, UnicodeError):
        return []
    return models


def build_bridge_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    # Project only operational fields. CLI errors can contain arbitrary stderr.
    paid = {}
    for entry in snap.get("paid", []):
        binding = (entry.get("coupling") or {}).get("binding")
        buckets = {b["window"]: {k: b.get(k) for k in ("remaining_pct", "effective_pct", "reset_utc")}
                   for b in entry.get("buckets", []) if not b.get("stale")}
        source = entry.get("source")
        if source == "log":
            source = "cached"
        error = "poll_failed" if entry.get("error") and source != "cached" else None
        if source == "unavailable" and not buckets:
            error = "usage_unavailable"
        paid[entry["pool"]] = dict(provider=entry.get("provider"), title=entry.get("title"),
            source=source, binding=binding if binding in ("5h", "weekly", "monthly", "exhausted") else None,
            buckets=buckets, retry_after_utc=entry.get("retry_after_utc"), error=error)
    gw = snap.get("gateway") or {}
    routes = gw.get("configured_routes")
    if routes is not None:
        routes = dict(local_providers=routes.get("local_providers", []), free_providers=routes.get("free_providers", []),
                      freepool_ids=routes.get("freepool_ids", []), virtual_keys=_virtual_limits(routes.get("virtual_keys", {})))
        if "free_aliases" in gw["configured_routes"]:
            routes["free_aliases"] = gw["configured_routes"]["free_aliases"]
    swap = next((s for s in snap.get("local", []) if s.get("id") == "local-llama-swap"), {})
    team = snap.get("teammates") or {}
    totals = team.get("totals", {})
    status = swap.get("status", "unconfigured")
    return dict(schema_version=1, observed_utc=snap["observed_utc"], paid=paid,
        gateway=dict(status=gw.get("status", "unconfigured"), url=_local_origin(gw.get("url")),
                     totals={k: _safe_int(v) for k, v in gw.get("totals", {}).items()
                             if k in _GATEWAY_FIELDS or k in ("keys_up", "providers_count")},
                     configured_routes=routes),
        local=dict(llama_swap=dict(status=status, url=_local_origin(swap.get("url")), paused=status == "paused",
            loaded_models=swap.get("loaded_models", []), configured_models=swap.get("configured_models", []),
            detail=swap.get("detail", "unconfigured"))),
        teammates=dict(available=team.get("available", False), **{k: totals.get(k, 0)
                       for k in ("running", "total", "succeeded", "failed")}))


def write_latest_snapshot(path: Path, snapshot: dict[str, Any]) -> None:
    payload = json.dumps(build_bridge_snapshot(snapshot), separators=(",", ":"), allow_nan=False).encode()
    if len(payload) >= 65536:
        raise ValueError("Bridge snapshot exceeds size limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix('.json.tmp')
    try:
        tmp = tmp_path.open('xb')
    except FileExistsError:
        # Another poll may still own the conventional staging file.
        tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.stem + '.', suffix='.tmp', delete=False)
        tmp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(payload)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _publish_snapshot(data_dir: Path, snap: dict[str, Any]) -> None:
    write_latest_snapshot(data_dir / "latest-snapshot.json", snap)


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------
def collect_snapshot(
    db_path: Path = DEFAULT_DB_PATH,
    history_db: Path = DEFAULT_HISTORY_DB,
    freepool_dir: Path = DEFAULT_FREEPOOL_DIR,
    data_dir: Path = DEFAULT_DATA_DIR,
    codex_dir: Path = DEFAULT_CODEX_DIR,
    hermes_dbs: list[tuple[str, Path]] | None = None,
    local_hosts_config: Path | None = DEFAULT_LOCAL_HOSTS_CONFIG,
    agy_exe: str | None = None,
    hermes_exe: str | None = None,
    providers_filter: list[str] | None = None,
    window_minutes: int = 60,
    min_points: int = 3,
    min_minutes: int = 3,
    no_network: bool = False,
    force_cooldown: bool = False,
    openrouter_live: dict[str, Any] | None = None,
    rate_since_utc: str | None = None,
    llama_swap_live: dict[str, Any] | None = None,
    bifrost_live: dict[str, Any] | None = None,
    teammates_db: Path | None = None,
    write_latest_snapshot: bool | None = None,
    scorecard_file: Path | None = None,
) -> dict[str, Any]:
    now = utc_now()
    con = open_db(db_path)
    try:
        # 1. Idempotent seed from real local history files
        seed_from_history_db(con, history_db)
        seed_from_claude_usage(con, data_dir / "claude-usage.jsonl")
        seed_from_astra_usage(con, data_dir / "astra-usage.jsonl")
        seed_from_codex_rollouts(con, codex_dir)

        # 2. Resolve binaries
        if agy_exe is None:
            agy_exe = resolve_exe(
                "agy",
                [
                    str(DEFAULT_LOCALAPPDATA / "Microsoft/WinGet/Packages/Google.AntigravityCLI*/agy.exe"),
                    str(DEFAULT_LOCALAPPDATA / "Microsoft/WinGet/Links/agy.exe"),
                ],
            )
        if hermes_exe is None:
            hermes_exe = resolve_exe(
                "hermes",
                [
                    str(DEFAULT_LOCALAPPDATA / "Microsoft/WindowsApps/hermes.exe"),
                    r"C:\Program Files\WindowsApps\NousResearchInc.HermesAgent*\app\resources\agent-payload\bin\hermes.exe",
                ],
            )

        hermes_pools = {
            "codex": ("openai-codex", "Codex"),
            "google": ("google-ai-ultra", "Google AI Ultra"),
            "anthropic": ("anthropic", "Claude OAuth"),
        }
        all_paid = ["agy", *hermes_pools]
        wanted = [p.lower() for p in providers_filter] if providers_filter else all_paid
        wanted = [p for p in all_paid if p in wanted]

        # Check persisted cooldowns (prevents hammering rate-limited endpoints like Anthropic OAuth)
        cooldowns = {
            row[0]: (parse_dt(row[1]), row[2])
            for row in con.execute("SELECT provider, retry_after_utc, note FROM provider_cooldowns").fetchall()
        }

        paid_results: dict[str, dict[str, Any]] = {}
        if not no_network:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(wanted))) as ex:
                futs: dict[str, concurrent.futures.Future] = {}
                for p in wanted:
                    slug, title = hermes_pools.get(p, (p, p))
                    cd = cooldowns.get(p)
                    if not force_cooldown and cd and cd[0] and cd[0] > now:
                        paid_results[p] = {
                            "provider": p,
                            "source": "cooldown_cache",
                            "pools": [
                                {
                                    "pool": slug,
                                    "title": title,
                                    "provider": p,
                                    "subtitle": "",
                                    "source": "cooldown",
                                    "buckets": [],
                                    "note": cd[1],
                                    "error": None,
                                    "retry_after_utc": iso_utc(cd[0]),
                                }
                            ],
                            "error": None,
                            "note": cd[1],
                            "retry_after": iso_utc(cd[0]),
                            "elapsed_ms": 0,
                        }
                        continue
                    if p == "agy":
                        futs[p] = ex.submit(poll_agy, agy_exe, now)
                    else:
                        futs[p] = ex.submit(
                            poll_hermes_provider, hermes_exe, p, slug, slug, title, now, codex_dir if p == "codex" else None
                        )
                for p, fut in futs.items():
                    r = fut.result()
                    paid_results[p] = r
                    if r.get("retry_after"):
                        con.execute(
                            """
                            INSERT INTO provider_cooldowns (provider, retry_after_utc, note)
                            VALUES (?, ?, ?)
                            ON CONFLICT(provider) DO UPDATE SET retry_after_utc=excluded.retry_after_utc, note=excluded.note
                            """,
                            (p, r["retry_after"], r.get("note")),
                        )
                    elif r.get("pools") and any(pe.get("buckets") for pe in r["pools"]):
                        con.execute("DELETE FROM provider_cooldowns WHERE provider = ?", (p,))

        # Flatten paid pools in deterministic order
        paid_pools: list[dict[str, Any]] = []
        for p in wanted:
            r = paid_results.get(p)
            if not r:
                continue
            if r.get("pools"):
                for pe in r["pools"]:
                    pe["elapsed_ms"] = r.get("elapsed_ms", 0)
                    paid_pools.append(pe)
            elif r.get("error"):
                paid_pools.append(
                    {
                        "pool": p,
                        "title": p,
                        "provider": p,
                        "subtitle": "",
                        "source": r.get("source", "live"),
                        "buckets": [],
                        "note": r.get("note"),
                        "error": r.get("error"),
                        "elapsed_ms": r.get("elapsed_ms", 0),
                    }
                )

        # 3. Record snapshots + live coupling + live Hermes token auto-pairing
        hermes_totals = read_hermes_token_totals(hermes_dbs if hermes_dbs is not None else DEFAULT_HERMES_DBS)
        if teammates_db is None:
            teammates_db = Path(os.getenv("PROVIDER_ROUTER_TEAMMATES_DB") or DEFAULT_TEAMMATES_DB)
        runs = _run_rows(teammates_db)
        teammates_summary = _run_summary(teammates_db, runs, now)
        hermes_totals.update(_agy_totals(runs))  # disjoint pools: only agy-acp
        if not no_network:
            record_live_observations(con, paid_pools, hermes_totals, now)
        con.commit()

        # 4. Compute dynamic coupling, token calibrations, burn rates, and Provider Router evals
        coupling_stats = compute_coupling_stats(con)
        for pe in paid_pools:
            # Restore only after recording live observations so cache hits never train calibration.
            if pe["source"] == "unavailable" and not pe["buckets"]:
                cached = cached_buckets(con, pe["pool"], now)
                if cached:
                    pe.update(source="cached", buckets=cached, error=None)
            pe["coupling"] = apply_dynamic_coupling(pe, coupling_stats)
            for b in pe.get("buckets") or []:
                b["burn"] = compute_burn_rates(
                    con,
                    pe["pool"],
                    b["window"],
                    b.get("reset_utc"),
                    window_minutes,
                    min_points,
                    min_minutes,
                    now,
                    rate_since_utc,
                )

        calibrations = compute_token_calibrations(con, paid_pools, coupling_stats, now=now)
        eval_summary = read_eval_summary(history_db)

        for pe in paid_pools:
            pe["calibrations"] = calibrations.get(pe["pool"], [])
            pe["evals"] = eval_summary["by_pool"].get(pe["pool"])

        if not no_network:
            refresh_openrouter_free_catalog(freepool_dir, now=now)

        eval_jsonl_file = data_dir / "eval-results.jsonl"
        freepool = read_freepool_endpoints(
            freepool_dir,
            history_db=history_db,
            openrouter_live=openrouter_live,
            now=now,
            eval_jsonl_file=eval_jsonl_file,
        )
        config = load_local_hosts_config(local_hosts_config)
        local_hw = read_local_endpoints(local_hosts_config, eval_summary, no_network=no_network,
                                        llama_swap_live=llama_swap_live, config=config,
                                        configured_models=read_llama_swap_models(data_dir / "llama-swap/config.yaml"))
        gateway = read_bifrost_gateway(config["bifrost"], bifrost_live, no_network=no_network)
        routes = read_bifrost_spec_summary(data_dir / "bifrost/spec.json")
        if gateway is not None:
            gateway["configured_routes"] = routes
        for entry in freepool:
            entry["bifrost_wired"] = entry["id"] in (routes or {}).get("freepool_ids", [])
        model_perf = build_model_performance(history_db, freepool_dir, calibrations, eval_jsonl_file=eval_jsonl_file,
                                             run_rows=runs, scorecard_file=scorecard_file or data_dir / "evals/scorecard.json")

        # Build flat calibration matrix rows (all normalized to weekly capacity!) + per-bill subscription rollups
        matrix_rows = []
        pool_titles = {p["pool"]: p["title"] for p in paid_pools}
        for pool, mods in sorted(calibrations.items()):
            cstat = coupling_stats.get(pool)
            for m in mods:
                wins = m["windows"]
                w_wk = wins.get("weekly")
                w_mo = wins.get("monthly")
                w_5h = wins.get("5h")
                if w_wk:
                    wk_norm = {
                        "subdivided_month": False,
                        "per_1pct_wk_tot": w_wk["tot_per_1pct"],
                        "per_1pct_wk_eq": w_wk["eq_per_1pct"],
                        "per_1pct_wk_io": w_wk["io_per_1pct"],
                        "per_1pct_wk_out": w_wk["out_per_1pct"],
                        "cap_wk_tot": w_wk["full_100pct_tot"],
                        "cap_wk_eq": w_wk["full_100pct_eq"],
                        "cap_wk_io": w_wk["full_100pct_io"],
                        "cap_wk_out": w_wk["full_100pct_out"],
                    }
                elif w_mo:
                    wk_norm = {
                        "subdivided_month": True,
                        "weeks_per_month": round(WEEKS_PER_MONTH, 2),
                        "per_1pct_wk_tot": round(w_mo["tot_per_1pct"] / WEEKS_PER_MONTH, 1),
                        "per_1pct_wk_eq": round(w_mo["eq_per_1pct"] / WEEKS_PER_MONTH, 1),
                        "per_1pct_wk_io": round(w_mo["io_per_1pct"] / WEEKS_PER_MONTH, 1),
                        "per_1pct_wk_out": round(w_mo["out_per_1pct"] / WEEKS_PER_MONTH, 1),
                        "cap_wk_tot": int(round(w_mo["full_100pct_tot"] / WEEKS_PER_MONTH)),
                        "cap_wk_eq": int(round(w_mo["full_100pct_eq"] / WEEKS_PER_MONTH)),
                        "cap_wk_io": int(round(w_mo["full_100pct_io"] / WEEKS_PER_MONTH)),
                        "cap_wk_out": int(round(w_mo["full_100pct_out"] / WEEKS_PER_MONTH)),
                    }
                elif w_5h:
                    wk_norm = {
                        "subdivided_month": False,
                        "per_1pct_wk_tot": w_5h["tot_per_1pct"],
                        "per_1pct_wk_eq": w_5h["eq_per_1pct"],
                        "per_1pct_wk_io": w_5h["io_per_1pct"],
                        "per_1pct_wk_out": w_5h["out_per_1pct"],
                        "cap_wk_tot": w_5h["full_100pct_tot"],
                        "cap_wk_eq": w_5h["full_100pct_eq"],
                        "cap_wk_io": w_5h["full_100pct_io"],
                        "cap_wk_out": w_5h["full_100pct_out"],
                    }
                else:
                    wk_norm = None

                matrix_rows.append(
                    {
                        "pool": pool,
                        "pool_title": pool_titles.get(pool, pool),
                        "model": m["model"],
                        "ratio_5h_to_wk": cstat["ratio_5h_to_wk"] if cstat else None,
                        "coupling_n": cstat["samples_n"] if cstat else 0,
                        "windows": m["windows"],
                        "weekly_norm": wk_norm,
                        "remaining_est": m["remaining_est"],
                        "confidence": m.get("confidence", "LOW"),
                        "iqr_pct": m.get("iqr_pct"),
                        "cache_hit_pct": m.get("cache_hit_pct", 0.0),
                        "cost_model": m.get("cost_model"),
                        "ext_burn_pct_24h": m.get("ext_burn_pct_24h", 0.0),
                    }
                )

        sub_rollups = build_subscription_rollups(matrix_rows)

        snap = {
            "schema_version": 1,
            "teammates": teammates_summary,
            "observed_utc": iso_utc(now),
            "db_path": str(db_path),
            "paid": paid_pools,
            "free": freepool,
            "local": local_hw,
            "gateway": gateway,
            "calibration_matrix": matrix_rows,
            "subscription_rollups": sub_rollups,
            "model_performance": model_perf,
            "eval_totals": eval_summary["totals"],
        }
        if write_latest_snapshot is True or (write_latest_snapshot is None and not no_network):
            _publish_snapshot(data_dir, snap)
        return snap
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", type=Path)
    ap.add_argument("--db", type=Path)
    ap.add_argument("--teammates-db", type=Path, default=os.environ.get("PROVIDER_ROUTER_TEAMMATES_DB") or DEFAULT_TEAMMATES_DB)
    ap.add_argument("--write-latest", "--write-latest-snapshot", dest="write_latest_snapshot",
                    action=argparse.BooleanOptionalAction, default=None)
    ap.add_argument("--freepool-dir", type=Path)
    ap.add_argument("--history-db", type=Path)
    ap.add_argument("--local-hosts-config", type=Path)
    ap.add_argument("--providers", default="", help="Comma-separated paid providers (agy,codex,google,anthropic)")
    ap.add_argument("--window-minutes", type=int, default=60)
    ap.add_argument("--min-points", type=int, default=3)
    ap.add_argument("--min-minutes", type=int, default=3)
    ap.add_argument("--no-network", action="store_true")
    ap.add_argument("--force-cooldown", action="store_true")
    ap.add_argument("--rate-since", default=None)
    ap.add_argument("--openrouter-live-json", default=None)
    ap.add_argument("--llama-swap-live-json", default=os.environ.get("PROVIDER_ROUTER_LLAMA_SWAP_LIVE_JSON"))
    ap.add_argument("--bifrost-live-json", default=os.environ.get("PROVIDER_ROUTER_BIFROST_LIVE_JSON"))
    args = ap.parse_args()

    def live_object(raw):
        if not raw:
            return None
        try:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
        return {"online": False}

    provs = [s.strip() for s in args.providers.split(",") if s.strip()] or None
    or_live = None
    or_raw = args.openrouter_live_json or os.environ.get("PROVIDER_ROUTER_OPENROUTER_LIVE_JSON")
    if or_raw:
        try:
            or_live = json.loads(or_raw)
        except ValueError:
            or_live = None

    data_dir = resolve_data_dir(args.data_dir)
    hosts = data_dir / "local-hosts.json"
    if args.data_dir is None and os.environ.get("PROVIDER_ROUTER_LOCAL_HOSTS_CONFIG"):
        hosts = Path(os.environ["PROVIDER_ROUTER_LOCAL_HOSTS_CONFIG"])
    snap = collect_snapshot(
        data_dir=data_dir,
        teammates_db=args.teammates_db, write_latest_snapshot=args.write_latest_snapshot,
        db_path=args.db or data_dir / "usage-watch.sqlite3",
        history_db=args.history_db or data_dir / "history.sqlite3",
        freepool_dir=args.freepool_dir or data_dir / "FreePool",
        local_hosts_config=args.local_hosts_config or hosts,
        providers_filter=provs,
        window_minutes=args.window_minutes,
        min_points=args.min_points,
        min_minutes=args.min_minutes,
        no_network=args.no_network,
        force_cooldown=args.force_cooldown,
        openrouter_live=or_live,
        llama_swap_live=live_object(args.llama_swap_live_json),
        bifrost_live=live_object(args.bifrost_live_json),
        rate_since_utc=args.rate_since,
    )
    print(json.dumps(snap))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
