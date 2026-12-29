"""Read-only herdr metadata. Cache projections, never raw worker responses."""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from .timeutil import iso_utc

_ACTIVE = ('building', 'testing', 'reviewing')
_TERMINAL = ('awaiting_hq', 'open')
_CACHE = {}
_FINISHED = {}


def _directory(path):
    try:
        return not path.is_symlink() and not path.is_junction() and path.is_dir()
    except OSError:
        return False


def herdr_rollout_dirs(herdr_dir: Path | None) -> list[Path]:
    if not herdr_dir or not _directory(herdr_dir / '.codex'):
        return []
    return [p for name in ('sessions', 'archived_sessions') if _directory(p := herdr_dir / '.codex' / name)]


def _status(data, mtime):
    phase = data.get('phase')
    if phase not in _ACTIVE + _TERMINAL:
        raise ValueError('unknown phase')
    paths, findings = data.get('paths'), data.get('findings')
    result = dict(phase=phase, display_status='verified' if phase == 'awaiting_hq' else phase,
                  updated_utc=iso_utc(datetime.fromtimestamp(mtime, timezone.utc)),
                  findings_count=len(findings) if isinstance(findings, list) else 0)
    for key in ('net_lines', 'path_count'):
        if type(data.get(key)) is int:
            result[key] = data[key]
    if isinstance(paths, list):
        result['paths'] = [x for x in paths if isinstance(x, str)]
        result.setdefault('path_count', len(paths))
    if isinstance(data.get('verdict'), str):
        result['verdict'] = data['verdict']
    if data.get('error'):
        # Free-form errors may contain credentials, paths or echoed prompts.
        result['error'] = f'{phase}: worker error'
    return result


def _worker(data):
    usage = data.get('usage')
    if not isinstance(usage, dict) or not isinstance(data.get('thread'), str):
        return {}
    inp, out = usage.get('input_tokens'), usage.get('output_tokens')
    cached, reasoning = usage.get('cached_input_tokens', 0), usage.get('reasoning_output_tokens', 0)
    if not all(type(x) is int and x >= 0 for x in (inp, out, cached, reasoning)):
        return {}
    uncached = max(0, inp - cached)
    return {UUID(data['thread']): dict(input_tokens=uncached, cache_read_tokens=cached, output_tokens=out,
                                       reasoning_tokens=reasoning, total_tokens=max(inp, cached) + out)}


def _project(name, data, mtime):
    if name == 'status.json':
        return _status(data, mtime)
    if name == 'baseline.json':
        source = data.get('source')
        if data.get('mode') == 'git' and isinstance(source, str) and source.strip():
            return Path(source.strip().replace('\\', '/')).name or 'unknown'
        return 'subset' if data.get('mode') == 'subset' else 'unknown'
    if name == 'order.json':
        correction = data.get('correction')
        return data.get('reviewer') == 'claude' or (isinstance(correction, dict) and correction.get('reviewer') == 'claude')
    return _worker(data)


def _read(path):
    key = str(path)
    stamp, prior = _CACHE.get(key, (None, None))
    fallback = None if path.name == 'order.json' else prior
    try:
        stat = path.stat(follow_symlinks=False)
        current = (stat.st_mtime_ns, stat.st_size)
        if current == stamp:
            return prior
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict):
            return fallback
        value = _project(path.name, data, stat.st_mtime)
        _CACHE[key] = current, value
        return value
    except (OSError, ValueError):
        return fallback


def _run_data(run):
    # Directory changes (e.g. a late atomic rename) invalidate terminal snapshots.
    try:
        stamp = run.stat().st_mtime_ns
    except OSError:
        stamp = None
    cached = _FINISHED.get(run)
    if cached and cached[0] == stamp:
        return cached[1:]
    status = _read(run / 'status.json')
    if not status:
        return None, []
    record = dict(status, run_id=run.name, project=_read(run / 'baseline.json') or 'unknown')
    workers = [_read(run / 'builder.json')]
    claude = _read(run / 'order.json')
    if claude is False:
        workers.append(_read(run / 'review.json'))
    if (stamp is not None and status['phase'] in _TERMINAL and record['project'] != 'unknown'
            and claude is not None and all(workers)):
        _FINISHED[run] = stamp, record, workers
    return record, workers


def read_herdr_state(herdr_dir: Path | None) -> tuple[dict[str, Any], dict[tuple[str, str], dict[str, int]]]:
    totals = dict(total=0, active=0, verified=0, open=0)
    active, recent = [], []
    summary = dict(available=False, root=str(herdr_dir or ''), totals=totals, active_runs=active,
                   active_projects=[], recent_runs=recent)
    if not herdr_dir or not _directory(herdr_dir / '.hq'):
        return summary, {}
    runs = herdr_dir / '.hq/runs'
    if not _directory(runs):
        return summary, {}
    try:
        entries = sorted(runs.iterdir(), key=lambda p: p.name, reverse=True)
    except OSError:
        return summary, {}
    summary['available'] = True
    seen, tokens = set(), Counter()
    for run in entries:
        if run.name.endswith('.tmp') or not _directory(run):
            continue
        record, workers = _run_data(run)
        if not record:
            continue
        totals['total'] += 1
        recent.append(record)
        if record['phase'] in _ACTIVE:
            active.append(record)
        else:
            totals[record['display_status']] += 1
        for worker in workers:
            for thread, usage in (worker or {}).items():
                if thread not in seen and usage['total_tokens']:
                    seen.add(thread)
                    tokens.update(usage)
    recent.sort(key=lambda r: (r['updated_utc'], r['run_id']), reverse=True)
    summary['recent_runs'] = recent[:12]
    totals['active'] = len(active)
    summary['active_projects'] = sorted({r['project'] for r in active})
    return summary, {('openai-codex', 'codex-herdr'): dict(tokens)} if tokens else {}
