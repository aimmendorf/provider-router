from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .freepool_catalog import FREEPOOL_META, _REMOVED_PAYG_PROVIDERS, _read_eval_jsonl_rows
from .teammates import _route, _run_rows, _timing
from .timeutil import _percentile, _safe_float, _safe_int, model_family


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


def _ledger_provider(provider: str) -> str:
    base = provider.removesuffix("-free")
    if base in FREEPOOL_META:
        return base
    return {"agy-acp": "agy", "local-llama-swap": "local-main"}.get(provider, provider)


def _scorecard_badges(path: Path) -> dict[tuple[str, str], tuple[str, float, int, bool, str | None]]:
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
        classes = entry.get("classes")
        counts = classes.values() if isinstance(classes, dict) else ()
        cases = sum(_safe_int(c.get("total")) for c in counts if isinstance(c, dict))
        badges[_ledger_provider(provider), model] = (grade, float(cap), cases, 0 < cases <= 6, entry.get("utc"))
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
        prov = _ledger_provider(prov)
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
        s['tier'] = 'free' if s['provider'] in FREEPOOL_META else tier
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
        prov = _ledger_provider(str(g.get("provider") or ""))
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
        grade, cap, cases, quick, utc = badges.get((s["provider"], s["model"]), (None,) * 5)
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
                "provider": s["provider"], "model": s["model"],
                "tier": s["tier"],
                "pool": s["pool"],
                "eval_tier": grade, "eval_cap_pct": cap,
                "eval_cases": cases, "eval_quick": quick, "eval_utc": utc,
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
