from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .timeutil import (
    DEFAULT_LOCALAPPDATA, _safe_float, _safe_int, iso_utc, model_family, parse_dt, utc_now,
)


def discover_hermes_dbs() -> list[tuple[str, Path]]:
    """Discover default + all profile Hermes state.db files dynamically."""
    hermes_dir = DEFAULT_LOCALAPPDATA / "hermes"
    profiles = sorted((hermes_dir / "profiles").glob("*/state.db"))
    return [("default", hermes_dir / "state.db")] + [(p.parent.name, p) for p in profiles]


DEFAULT_HERMES_DBS = discover_hermes_dbs()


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


def _paid_teammate_totals(rows):
    totals = _agy_totals(rows)
    direct = ("openai-codex", "google-ai-ultra")
    for row in rows or ():
        provider = row["provider"]
        if str(provider or "").lower().startswith(("bifrost", "local", "free")):
            continue
        pool = provider if provider in direct else row["requested_route"]
        if (provider == "agy-acp" or pool not in direct or row["status"] not in ("succeeded", "failed", "completed")
                or row["usage_source"] != "final" or row["usage_issue"] is not None
                or _safe_int(row["tokens_total"]) <= 0):
            continue
        acc = totals.setdefault((pool, model_family(row["model"], pool)), {})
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
