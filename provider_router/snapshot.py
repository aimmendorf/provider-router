"""Provider Router usage, dynamic window coupling, and token-to-quota calibration engine.

Zero third-party dependencies (Python stdlib only). Reads local ledgers read-only,
polls official CLIs (agy, hermes) in parallel, persists poll/calibration history in
a private SQLite DB, and never reads or emits secret credentials.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .calibration import (
    apply_dynamic_coupling, build_subscription_rollups, compute_coupling_stats,
    compute_token_calibrations,
)
from .db import (
    open_db, seed_from_astra_usage, seed_from_claude_usage, seed_from_codex_rollouts,
    seed_from_history_db,
)
from .freepool import read_freepool_endpoints
from .freepool_catalog import refresh_openrouter_free_catalog
from .ledger import build_model_performance, read_eval_summary
from .local_stack import (
    _GATEWAY_FIELDS, _local_origin, _virtual_limits, load_local_hosts_config, read_bifrost_gateway,
    read_bifrost_spec_summary, read_llama_swap_models, read_local_endpoints,
)
from .observations import compute_burn_rates, record_live_observations
from .pollers import (hydrate_cached_paid, load_persisted_plans, poll_agy, poll_hermes_provider,
                      resolve_exe, resolve_wanted_providers)
from .herdr import herdr_rollout_dirs, read_herdr_state
from .teammates import (
    DEFAULT_HERMES_DBS, _paid_teammate_totals, _run_rows, _run_summary, read_hermes_token_totals,
)
from .timeutil import (
    DEFAULT_CODEX_DIR, DEFAULT_DATA_DIR, DEFAULT_DB_PATH, DEFAULT_FREEPOOL_DIR, DEFAULT_HISTORY_DB,
    DEFAULT_LOCALAPPDATA, DEFAULT_LOCAL_HOSTS_CONFIG, DEFAULT_TEAMMATES_DB, WEEKS_PER_MONTH,
    _safe_int, iso_utc, parse_dt, resolve_data_dir, utc_now,
)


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
    hq = snap.get("herdr") or {}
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
        herdr=dict(available=hq.get("available", False), active_projects=hq.get("active_projects", []),
                   **{k: hq.get("totals", {}).get(k, 0) for k in ("active", "verified", "open", "total")}),
        teammates=dict(available=team.get("available", False), **{k: totals.get(k, 0)
                       for k in ("running", "total", "succeeded", "failed")}))


def write_latest_snapshot(path: Path, snapshot: dict[str, Any]) -> None:
    bridge = build_bridge_snapshot(snapshot)
    if not (snapshot.get("herdr") or {}).get("root"):  # Preserve the unconfigured v1 wire contract.
        bridge.pop("herdr", None)
    payload = json.dumps(bridge, separators=(",", ":"), allow_nan=False).encode()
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
def _merge_totals(target, *sources):
    for source in sources:
        for key, channels in source.items():
            dest = target.setdefault(key, {})
            for channel, count in channels.items():
                dest[channel] = dest.get(channel, 0) + count


def _restore_empty_pools(con, provider, result, hermes_pools, now):
    rows = result.get("pools") or []
    if result.get("unconfigured") or any(row.get("buckets") or row.get("source") == "cooldown" for row in rows):
        return rows
    cached = hydrate_cached_paid(con, [provider], hermes_pools, now)
    if not cached:
        return rows
    reason = next((r.get("note") or r.get("error") for r in [result, *rows]
                   if r.get("note") or r.get("error")), "empty poll")
    for row in cached:
        row.update(note=f"cached fallback: {reason}"[:240], elapsed_ms=result.get("elapsed_ms", 0))
    return cached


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
    herdr_dir: Path | None = None,
    disabled_providers: list[str] | None = None,
) -> dict[str, Any]:
    now = utc_now()
    con = open_db(db_path)
    try:
        # 1. Idempotent seed from real local history files
        seed_from_history_db(con, history_db)
        seed_from_claude_usage(con, data_dir / "claude-usage.jsonl")
        seed_from_astra_usage(con, data_dir / "astra-usage.jsonl")
        config = load_local_hosts_config(local_hosts_config)
        root = herdr_dir or os.getenv("PROVIDER_ROUTER_HERDR_DIR", "").strip() or (config.get("herdr_dir") or "").strip()
        resolved_herdr = Path(os.path.expandvars(os.path.expanduser(str(root)))) if root else None
        rollouts = [codex_dir, *herdr_rollout_dirs(resolved_herdr)]
        seed_from_codex_rollouts(con, rollouts)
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
                prefer_fallbacks=True,
            )
        hermes_pools = {
            "codex": ("openai-codex", "Codex"),
            "google": ("google-ai-ultra", "Google AI Ultra"),
            "anthropic": ("anthropic", "Claude OAuth"),
        }
        all_paid = ["agy", *hermes_pools]
        wanted = resolve_wanted_providers(all_paid, providers_filter, disabled_providers, config)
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
                            poll_hermes_provider, hermes_exe, p, slug, slug, title, now, rollouts if p == "codex" else None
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

        # 3. Record snapshots + live coupling + live Hermes token auto-pairing
        hermes_totals = read_hermes_token_totals(hermes_dbs if hermes_dbs is not None else DEFAULT_HERMES_DBS)
        if teammates_db is None:
            teammates_db = Path(os.getenv("PROVIDER_ROUTER_TEAMMATES_DB") or DEFAULT_TEAMMATES_DB)
        runs = _run_rows(teammates_db)
        teammates_summary = _run_summary(teammates_db, runs, now)
        herdr_summary, worker_totals = read_herdr_state(resolved_herdr)
        _merge_totals(hermes_totals, _paid_teammate_totals(runs), worker_totals)
        if no_network:
            paid_pools = hydrate_cached_paid(con, wanted, hermes_pools, now)
        else:
            persisted_plans = load_persisted_plans(con)
            live_pools = []
            for p in wanted:
                r = paid_results[p]
                if not r.get("pools") and r.get("error"):
                    r["pools"] = [dict(pool=p, title=p, provider=p, subtitle="", source=r.get("source", "live"),
                                       buckets=[], note=r.get("note"), error=r["error"])]
                for pe in r.get("pools") or []:
                    pe["elapsed_ms"] = r.get("elapsed_ms", 0)
                    pe["plan"] = pe.get("plan") or persisted_plans.get(pe["pool"], "")
                    live_pools.append(pe)
            record_live_observations(con, live_pools, hermes_totals, now)
            # Restore only after recording so cache hits never train calibration.
            paid_pools = [pe for p in wanted
                          for pe in _restore_empty_pools(con, p, paid_results[p], hermes_pools, now)]
        con.commit()
        # 4. Compute dynamic coupling, token calibrations, burn rates, and Provider Router evals
        coupling_stats = compute_coupling_stats(con, {p["pool"]: p.get("plan", "") for p in paid_pools})
        for pe in paid_pools:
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
        local_hw = read_local_endpoints(local_hosts_config, eval_summary, no_network=no_network,
                                        llama_swap_live=llama_swap_live, config=config,
                                        configured_models=read_llama_swap_models(data_dir / "llama-swap/config.yaml"))
        gateway = read_bifrost_gateway(config["bifrost"], bifrost_live, no_network=no_network)
        routes = read_bifrost_spec_summary(data_dir / "bifrost/spec.json")
        if gateway is not None:
            gateway["configured_routes"] = routes
        archived_fp = set(config.get("archived_freepool", []))
        for entry in freepool:
            entry["archived"] = entry["id"] in archived_fp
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
            "herdr": herdr_summary,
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
    ap.add_argument("--herdr-dir", type=Path)
    ap.add_argument("--teammates-db", type=Path, default=os.environ.get("PROVIDER_ROUTER_TEAMMATES_DB") or DEFAULT_TEAMMATES_DB)
    ap.add_argument("--write-latest", "--write-latest-snapshot", dest="write_latest_snapshot",
                    action=argparse.BooleanOptionalAction, default=None)
    ap.add_argument("--freepool-dir", type=Path)
    ap.add_argument("--history-db", type=Path)
    ap.add_argument("--local-hosts-config", type=Path)
    ap.add_argument("--providers", default="", help="Comma-separated paid providers (agy,codex,google,anthropic)")
    ap.add_argument("--disabled-providers", help="Comma-separated paid providers to skip unless --providers is set")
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

    provs = [s.strip().lower() for s in args.providers.split(",") if s.strip()] or None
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
        herdr_dir=args.herdr_dir,
        teammates_db=args.teammates_db, write_latest_snapshot=args.write_latest_snapshot,
        db_path=args.db or data_dir / "usage-watch.sqlite3",
        history_db=args.history_db or data_dir / "history.sqlite3",
        freepool_dir=args.freepool_dir or data_dir / "FreePool",
        local_hosts_config=args.local_hosts_config or hosts,
        providers_filter=provs,
        disabled_providers=args.disabled_providers.split(",") if args.disabled_providers is not None else None,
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
