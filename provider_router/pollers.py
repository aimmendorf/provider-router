from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import cached_buckets, rollout_files
from .timeutil import WINDOW_ORDER, iso_utc, norm_window, parse_dt, parse_retry_after


def resolve_wanted_providers(all_paid, providers_filter, disabled_providers, config):
    if providers_filter:
        return providers_filter
    if disabled_providers is None:
        env = os.getenv("PROVIDER_ROUTER_DISABLED_PROVIDERS")
        disabled_providers = env.split(",") if env is not None else config.get("disabled_providers", [])
    disabled = {p.strip().lower() for p in disabled_providers}
    return [p for p in all_paid if p not in disabled]


def load_persisted_plans(con) -> dict[str, str]:
    return dict(con.execute("SELECT substr(key, 6), value FROM meta WHERE key GLOB 'plan:*'"))


def hydrate_cached_paid(con, wanted, hermes_pools, now) -> list[dict[str, Any]]:
    plans = load_persisted_plans(con)
    paid = []
    for provider in wanted:
        slug, title = hermes_pools.get(provider, (None, None))
        pools = con.execute("SELECT DISTINCT pool FROM poll_snapshots WHERE provider = ? ORDER BY pool", (provider,))
        for (pool,) in pools:
            if provider == "agy" and pool.startswith("agy:"):
                title = pool[4:]
            elif pool != slug:
                continue
            buckets = cached_buckets(con, pool, now)
            if not buckets:
                continue
            plan = plans.get(pool, "")
            paid.append(dict(provider=provider, pool=pool, source="cached", plan=plan, buckets=buckets,
                             title=f"{title} ({plan.capitalize()})" if plan else title,
                             subtitle="", note=None, error=None, elapsed_ms=0))
    return paid


def resolve_exe(name: str, fallbacks: list[str], *, prefer_fallbacks: bool = False) -> str | None:
    if not prefer_fallbacks and (hit := shutil.which(name)):
        return hit
    for pat in fallbacks:
        matches = [path for path in glob.glob(pat) if os.path.isfile(path)]
        if matches:
            return max(matches, key=os.path.getmtime)
    return shutil.which(name) if prefer_fallbacks else None


def run_cli_json(cmd: list[str], timeout_s: int = 20) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            env={k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH")},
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
    rc, out, err = run_cli_json([agy_exe, "usage", "--json"], timeout_s=30)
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
    codex_dir: Path | list[Path] | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    res_err = None
    unavail = None
    retry_after = None
    unconfigured = False
    buckets: list[dict[str, Any]] = []
    title = default_title
    plan = None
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
                plan = str(data.get("plan") or "").strip()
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
    if provider_key == "codex" and not buckets and codex_dir:
        fb = read_codex_rollout_latest(codex_dir, now)
        if fb:
            title, buckets = fb
            plan = title.partition('(')[2].rstrip(')')
            source = "log"
            res_err = None
            unavail = None

    ms = int((time.perf_counter() - t0) * 1000)
    pool_entry = {
        "pool": pool_id,
        "plan": str(plan or '').strip().lower(),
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


def read_codex_rollout_latest(codex_dir: Path | list[Path], now: datetime) -> tuple[str, list[dict[str, Any]]] | None:
    for fpath in rollout_files(codex_dir, 6):
        try:
            with fpath.open('rb') as stream:
                lines = deque((line for line in stream if b'"rate_limits"' in line and b'"token_count"' in line), 400)
        except OSError:
            continue
        for line in reversed(lines):
            try:
                obj = json.loads(line)
                rl = (obj.get("payload") or {}).get("rate_limits")
                if not rl:
                    continue
                asof = parse_dt(obj.get("timestamp")) or now
                plan = str(rl.get("plan_type") or '').strip()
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
                if buckets:
                    return title, buckets
            except ValueError:
                continue
    return None
