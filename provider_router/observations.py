from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .timeutil import iso_utc, parse_dt


def _plan_changed(con, pool, plan):
    """Never pair counters across a subscription change, even with identical reset dates."""
    key = f"live_plan:{pool}"
    previous = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if previous == (plan,):
        return False
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, plan))
    if previous:
        con.execute("DELETE FROM token_watermarks WHERE pool=?", (pool,))
    return bool(previous)


def record_live_observations(
    con: sqlite3.Connection,
    paid_pools: list[dict[str, Any]],
    hermes_totals: dict[tuple[str, str], dict[str, int]],
    now: datetime,
) -> None:
    ts = iso_utc(now) or ""
    assert ts
    plans = {p["pool"]: str(p.get("plan") or "").strip().lower() for p in paid_pools}
    # Load previous latest snapshot per (pool, window) BEFORE inserting current
    prev_snaps: dict[tuple[str, str], tuple[float, str | None, str]] = {}
    for pool, win, rem, rst, pts in con.execute(
        """
        SELECT p.pool, p.window, p.remaining_pct, p.reset_utc, p.ts_utc
        FROM poll_snapshots p
        JOIN (
            SELECT pool, window, MAX(id) AS mid
            FROM poll_snapshots GROUP BY pool, window
        ) m ON p.id = m.mid
        """
    ).fetchall():
        prev_snaps[(pool, win)] = (float(rem), rst, pts)

    # Record current snapshots + live dynamic coupling pairs
    live_deltas: dict[tuple[str, str], float] = {}
    cur_resets: dict[tuple[str, str], str | None] = {}
    for p in paid_pools:
        pool = p["pool"]
        changed = p.get("buckets") and _plan_changed(con, pool, plans[pool])
        prov, src = p["provider"], p.get("source", "live")
        if src == "live" and plans[pool]:
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"plan:{pool}", plans[pool]))
        cur_by_win: dict[str, dict[str, Any]] = {}
        for b in p.get("buckets") or []:
            if b.get("stale"):
                continue
            win = b["window"]
            rem = float(b["remaining_pct"])
            rst = b.get("reset_utc")
            cur_by_win[win] = b
            cur_resets[(pool, win)] = rst
            prev = None if changed else prev_snaps.get((pool, win))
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
                (source_key, ts_utc, pool, delta_5h, delta_wk, source, plan_tag)
                VALUES (?, ?, ?, ?, ?, 'live_poll', ?)
                """,
                (f"live_couple:{pool}:{ts}", ts, pool, d5, dw, plans[pool]),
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
                 reasoning_tokens, total_tokens, source, plan_tag)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'live_auto_pair', ?)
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
                    dom_dt["total_tokens"], plans[pool],
                ),
            )

        # Advance ONLY this window's watermarks now that the tick was accounted for
        for fam, cur_t in fams.items():
            _upsert_wm(f"hermes:{pool}:{fam}:{win}", pool, fam, win, cur_rst, cur_t)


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
