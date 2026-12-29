from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .freepool_catalog import (
    FREEPOOL_META, _has_cloudflare_account_id, _is_openrouter_rolling_alias, _read_eval_jsonl_rows,
)
from .timeutil import _percentile, _safe_float, _safe_int, parse_dt, utc_now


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
                quiz_by_prov.setdefault(str(row[0]), []).append({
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
                })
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
            pm = per_model.setdefault(m,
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
            pm = per_model.setdefault(m,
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
            pm = per_model.setdefault(m,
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
            last_outcome in ("pass", "answered") or transient_congestion or per_model_quirk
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
            models_out.append({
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
            })

        entries.append({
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
        })

    order_rank = {"ready": 0, "degraded": 1, "catalog_only": 2, "untested": 3, "blocked": 4, "needs_setup": 5, "suspended": 6, "no_key": 7}
    entries.sort(key=lambda e: (order_rank.get(e["health"], 9), e["id"]))
    return entries
