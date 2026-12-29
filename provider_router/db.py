from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .timeutil import WINDOW_ORDER, iso_utc, model_family, norm_window, parse_dt, utc_now


def plan_rows(rows, active_plans):
    """Rows start with pool and end with plan_tag. Preserve history until a match exists."""
    plans = {p: str(v or '').strip().lower() for p, v in (active_plans or {}).items()}
    matched = {r[0] for r in rows if r[-1] and r[-1] == plans.get(r[0])}
    return (r for r in rows if r[0] not in matched or r[-1] == plans[r[0]])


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
    for table in ('token_cal_samples', 'coupling_samples'):
        if 'plan_tag' not in {r[1] for r in con.execute(f'PRAGMA table_info({table})')}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN plan_tag TEXT NOT NULL DEFAULT ''")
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


def rollout_files(codex_dir, limit):
    files = {}
    for root in [codex_dir] if isinstance(codex_dir, Path) else codex_dir:
        for folder, dirs, names in root.walk():
            dirs[:] = [d for d in dirs if not (folder / d).is_junction()]
            for name in names:
                if name.startswith('rollout-') and name.endswith('.jsonl'):
                    path = folder / name
                    try:
                        if not path.is_symlink() and path.is_file():
                            files[path] = path.stat().st_mtime_ns
                    except OSError:
                        continue
    return sorted(files, key=files.get, reverse=True)[:limit]


def seed_from_codex_rollouts(con: sqlite3.Connection, codex_dir: Path | list[Path], max_files: int = 8) -> None:
    pool = "openai-codex"
    for fpath in rollout_files(codex_dir, max_files):
        fname = fpath.name
        # Track last tick anchors per window so integer-percent meters accumulate
        # ALL intermediate tokens between ticks (eliminating single-turn selection bias).
        anchor_5h = None
        anchor_wk = None
        anchor_cp = None
        try:
            with fpath.open("rb") as fh:
                for lno, line in enumerate(fh):
                    if b'"token_count"' not in line or b'"rate_limits"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    p = obj.get("payload") or {}
                    info = p.get("info") or {}
                    tot_u = info.get("total_token_usage") or {}
                    rl = p.get("rate_limits") or {}
                    plan_tag = str(rl.get('plan_type') or '').strip().lower()
                    pr, sec = rl.get("primary") or {}, rl.get("secondary") or {}
                    if str(pr.get('window_minutes')) == '10080':
                        pr, sec = sec, pr
                    if not pr and sec.get('used_percent') is not None:
                        pr = {'used_percent': 0}  # no session ticks for a weekly-only plan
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
                        (plan_tag, pr.get("resets_at")),
                        float(sec["used_percent"]),
                        (plan_tag, sec.get("resets_at")),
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
                                 input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source, plan_tag)
                                VALUES (?, ?, ?, 'codex-session', '5h', ?, ?, ?, ?, ?, ?, 'codex_rollout', ?)
                                """,
                                (f"codex_acc:{fname}:{lno}:5h", cur[1], pool, d5, uncached_in, dout, dcache, dreas, dtot, plan_tag),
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
                                 input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source, plan_tag)
                                VALUES (?, ?, ?, 'codex-session', 'weekly', ?, ?, ?, ?, ?, ?, 'codex_rollout', ?)
                                """,
                                (f"codex_acc:{fname}:{lno}:wk", cur[1], pool, dw, uncached_in, dout, dcache, dreas, dtot, plan_tag),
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
                                (source_key, ts_utc, pool, delta_5h, delta_wk, source, plan_tag)
                                VALUES (?, ?, ?, ?, ?, 'codex_rollout', ?)
                                """,
                                (f"codex_couple_acc:{fname}:{lno}", cur[1], pool, d5c, dwc, plan_tag),
                            )
                        anchor_cp = cur
        except OSError:
            continue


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
