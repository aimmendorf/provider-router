"""Read-only chart queries and live telemetry calculations."""
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from typing import Any

from .local_stack import _gateway_rollup
from .timeutil import iso_utc, parse_dt, utc_now


_WINDOW = {'5h': 18000, 'daily': 86400, 'weekly': 604800, 'monthly': 2629800}


def _sample(points, limit):
    if len(points) <= limit:
        return points
    # Reserve endpoint buckets. Each interior bucket retains its deepest drop.
    count, width = limit - 2, len(points) - 2
    result = [points[0]]
    for i in range(count):
        bucket = points[1 + i * width // count:1 + (i + 1) * width // count]
        result.append(min(bucket, key=lambda p: p['remaining_pct']))
    return result + [points[-1]]


def query_quota_history(db_path: Path, *, hours: float = 24.0, max_points: int = 120,
                        now: datetime | None = None) -> dict[str, Any]:
    hours = min(168., max(1., hours))
    limit = min(240, max(10, max_points))
    now = now or utc_now()
    series = {}
    if not db_path.is_file():
        return dict(hours=hours, series=series)
    bounds = iso_utc(now - timedelta(hours=hours)), iso_utc(now)
    with closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        for row in db.execute('SELECT pool, window, ts_utc, remaining_pct, reset_utc FROM poll_snapshots '
                              'WHERE ts_utc BETWEEN ? AND ? ORDER BY ts_utc ASC', bounds):
            point = dict(row)
            key = point.pop('pool') + '|' + point.pop('window')
            series.setdefault(key, []).append(point)
    return dict(hours=hours, max_points=limit, observed_utc=bounds[1],
                series={k: _sample(v, limit) for k, v in series.items()})


def compute_pace_metrics(paid_pools: list[dict[str, Any]], now: datetime) -> dict[str, dict[str, Any]]:
    result = {}
    for pool in paid_pools:
        for b in pool.get('buckets') or []:
            window = b.get('window')
            reset = parse_dt(b.get('reset_utc'))
            raw = b.get('remaining_pct')
            eff = b.get('effective_pct')
            pct = raw if raw is not None else eff
            if b.get('stale') or not reset or reset <= now or window not in _WINDOW or pct is None:
                continue
            headroom = eff if eff is not None else pct
            remaining = (reset - now).total_seconds()
            elapsed = max(0., 100 * (1 - remaining / _WINDOW[window]))
            used = 100 - pct
            ratio = round(used / max(1., elapsed), 2)
            status = ('critical' if headroom <= 10 or ratio >= 1.5 else 'over' if ratio > 1.15
                      else 'on_pace' if ratio >= .75 else 'under')
            result[pool['pool'] + '|' + window] = dict(remaining_s=remaining, window_elapsed_pct=elapsed,
                quota_used_pct=used, pace_ratio=ratio, pace_status=status)
    return result


def _counts(gateway):
    t = _gateway_rollup(gateway['metrics'])[0] if 'metrics' in gateway else gateway.get('totals', gateway)
    limited = t.get('provider_rate_limited_429', 0) + t.get('policy_rate_limited_429', 0)
    errors = t.get('other_errors', 0)
    return dict(req_per_min=t.get('success', 0) + limited + errors,
                tok_per_s=t.get('input_tokens', 0) + t.get('output_tokens', 0),
                rate_limit_429_per_min=limited, err_per_min=errors)


def compute_gateway_deltas(prev_gateway: dict | None, cur_gateway: dict | None, dt_seconds: float) -> dict[str, Any]:
    cur = cur_gateway or {}
    before = _counts(prev_gateway or {})
    result = {}
    for name, count in _counts(cur).items():
        change = max(0, count - before[name]) if prev_gateway and dt_seconds > 0 else 0
        result[name] = round(change * (1 if name == 'tok_per_s' else 60) / dt_seconds, 3) if change else 0
    if 'metrics' in cur:
        raw = cur['metrics']
        inference = {p: {m: row for m, row in models.items() if m} for p, models in raw.items()}
        result['inference_totals'] = _gateway_rollup({p: v for p, v in inference.items() if v})[0]
        result['control_errors'] = sum(models.get('', {}).get(k, 0) for models in raw.values()
            for k in ('other_errors', 'provider_rate_limited_429', 'policy_rate_limited_429'))
    return result