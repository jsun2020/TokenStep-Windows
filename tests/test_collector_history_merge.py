# -*- coding: utf-8 -*-
"""Tests for the high-water-mark history merge (_merge_daily_history + goal_days).

Regression for the "达标天数 dropped 26 -> 14 while 活跃天数 rose 36 -> 39" bug:
the snapshot is recomputed from currently-readable upstream logs each refresh, so
past days lose tokens as logs rotate/expire, making cumulative / active-day /
goal-met counters drift DOWN over time. The merge keeps the larger per-day total
against the last persisted snapshot so those stats stay monotonic.

No pytest dependency. Run with:
    python -m tests.test_collector_history_merge
    python tests/test_collector_history_merge.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tokenstep import collector  # noqa: E402


def _row(date: str, tokens: int, cost: float = 0.0) -> dict:
    return {"date": date, "tools": {}, "total_tokens": tokens, "cost": cost}


def test_keeps_higher_past_day_total() -> None:
    # Previous recorded 200M for a past day; fresh recompute lost logs (50M).
    previous = {"daily": [_row("2026-06-10", 200_000_000)]}
    fresh = {"daily": [_row("2026-06-10", 50_000_000)], "totals": {}}
    collector._merge_daily_history(fresh, previous)
    by_date = {r["date"]: r for r in fresh["daily"]}
    assert by_date["2026-06-10"]["total_tokens"] == 200_000_000, fresh["daily"]


def test_keeps_days_dropped_from_fresh() -> None:
    # A day whose upstream logs are entirely gone is absent from fresh but kept.
    previous = {"daily": [_row("2026-06-01", 120_000_000), _row("2026-06-02", 90_000_000)]}
    fresh = {"daily": [_row("2026-06-02", 90_000_000)], "totals": {}}
    collector._merge_daily_history(fresh, previous)
    dates = {r["date"] for r in fresh["daily"]}
    assert dates == {"2026-06-01", "2026-06-02"}, dates


def test_today_growth_uses_max() -> None:
    # Today's row legitimately grows during the day -> fresh (larger) wins.
    previous = {"daily": [_row("2026-06-24", 1_000_000)]}
    fresh = {"daily": [_row("2026-06-24", 5_000_000)], "totals": {}}
    collector._merge_daily_history(fresh, previous)
    assert fresh["daily"][0]["total_tokens"] == 5_000_000, fresh["daily"]


def test_recomputes_cumulative_and_active_days() -> None:
    previous = {"daily": [_row("2026-06-01", 200_000_000), _row("2026-06-02", 0)]}
    fresh = {"daily": [_row("2026-06-01", 50_000_000), _row("2026-06-03", 30_000_000)],
             "totals": {}}
    collector._merge_daily_history(fresh, previous)
    # merged: 06-01 -> 200M (kept), 06-02 -> 0 (kept), 06-03 -> 30M (new)
    assert fresh["totals"]["tokens"] == 230_000_000, fresh["totals"]
    assert fresh["totals"]["active_days"] == 2, fresh["totals"]  # 06-02 has 0 tokens


def test_goal_days_stays_monotonic_after_merge() -> None:
    # The headline bug: three past days cleared 1亿; a fresh recompute drops two
    # of them below the line. After the merge, goal_days must still be 3, not 1.
    goal = 100_000_000
    previous = {"daily": [
        _row("2026-06-05", 120_000_000),
        _row("2026-06-06", 150_000_000),
        _row("2026-06-07", 110_000_000),
    ]}
    fresh = {"daily": [
        _row("2026-06-05", 40_000_000),   # logs rotated
        _row("2026-06-06", 150_000_000),  # intact
        _row("2026-06-07", 30_000_000),   # logs rotated
    ], "totals": {}}
    assert collector.goal_days(fresh, goal) == 1, "precondition: pre-merge it dropped"
    collector._merge_daily_history(fresh, previous)
    assert collector.goal_days(fresh, goal) == 3, fresh["daily"]


def test_empty_previous_is_noop_passthrough() -> None:
    fresh = {"daily": [_row("2026-06-24", 7_000_000)], "totals": {}}
    collector._merge_daily_history(fresh, {"daily": []})
    assert fresh["totals"]["tokens"] == 7_000_000, fresh["totals"]
    assert fresh["totals"]["active_days"] == 1, fresh["totals"]


def _runner() -> int:
    tests = [
        (n, f) for n, f in sorted(globals().items())
        if n.startswith("test_") and callable(f)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc!r}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_runner())
