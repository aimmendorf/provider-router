from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any
from .db import plan_rows
from .timeutil import iso_utc, utc_now, weighted_equiv_tokens


def compute_coupling_stats(con: sqlite3.Connection, active_plans: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Compute robust 5h/weekly coupling ratio per pool (ignoring impossible d5 < dw async lag)."""
    grouped: dict[str, list[tuple[float, float, str]]] = {}
    rows = con.execute("SELECT pool, delta_5h, delta_wk, source, plan_tag FROM coupling_samples").fetchall()
    for pool, d5, dw, src, _ in plan_rows(rows, active_plans):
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


def apply_dynamic_coupling(pool_entry: dict[str, Any], coupling_stats: dict[str, dict[str, Any]]) -> dict[str, Any]:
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
    plans = {p["pool"]: p.get("plan") for p in paid_pools}
    ext_burn_by_pool: dict[str, float] = {}
    for pool, sdp in con.execute(
        "SELECT pool, SUM(delta_pct) FROM external_burn_events WHERE ts_utc >= ? GROUP BY pool",
        (day_ago,),
    ).fetchall():
        ext_burn_by_pool[str(pool)] = round(float(sdp or 0.0), 2)
    weekly_only = {p["pool"] for p in paid_pools if {b["window"] for b in p.get("buckets") or []} == {"weekly"}}
    raw_rows = con.execute(
        """
        SELECT pool, model_hint, window, delta_pct,
               input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
               reasoning_tokens, total_tokens, source, plan_tag
        FROM token_cal_samples
        WHERE delta_pct > 0
        """
    ).fetchall()
    grouped: dict[tuple[str, str, str], list[tuple[Any, ...]]] = {}
    for row in plan_rows(raw_rows, plans):
        if row[0] in weekly_only and row[2] == "5h":
            continue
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
        elif k and pool not in weekly_only and "weekly" in win_map and "5h" not in win_map:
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


def build_subscription_rollups(matrix_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate weekly-normalized capacity by billing subscription (1 representative model per pool, no double-counting)."""
    codex = next((r.get("pool_title") or "" for r in matrix_rows if r["pool"] == "openai-codex"), "")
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
            "title": f"{codex} (1 bill)" if "(" in codex else "ChatGPT Plus / Codex (1 bill)",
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
