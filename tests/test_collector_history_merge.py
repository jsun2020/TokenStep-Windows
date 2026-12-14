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


def _tool_row(date: str, tools: dict, cost: float = 0.0) -> dict:
    return {
        "date": date,
        "tools": dict(tools),
        "total_tokens": sum(tools.values()),
        "cost": cost,
    }


def test_recalibration_accepts_lower_recomputed_days() -> None:
    """A revision bump is a correction, not erosion -- fresh values win.

    The high-water-mark rule exists because a past day's usage cannot un-happen.
    But when the accounting revision changes, the stored number was produced by
    a method we have since corrected, so it must be allowed to go down.
    """
    previous = {"daily": [_row("2026-07-01", 200_000_000), _row("2026-07-02", 90_000_000)]}
    fresh = {"daily": [_row("2026-07-02", 88_000_000)], "totals": {}}
    collector._merge_daily_history(fresh, previous, recalibrating=True)
    by_date = {r["date"]: r["total_tokens"] for r in fresh["daily"]}
    # The recomputed day takes the new (lower) value...
    assert by_date["2026-07-02"] == 88_000_000, by_date
    # ...but a day the recomputation never covered is still kept, so a
    # recalibration cannot truncate history it did not re-measure.
    assert by_date["2026-07-01"] == 200_000_000, by_date
    assert fresh["totals"]["tokens"] == 288_000_000, fresh["totals"]


def test_recalibration_only_lets_the_recalibrated_tool_drop() -> None:
    """Claude Code's session logs rotate; a lower reading there is erosion.

    Both causes of a decrease look identical in the day total, so the relaxation
    has to be per tool -- otherwise a Codex revision bump silently discards every
    Claude Code day whose logs have since aged out.
    """
    previous = {
        "daily": [
            _tool_row("2026-07-01", {"Codex": 100_000_000, "Claude Code": 180_000_000}, cost=28.0)
        ]
    }
    fresh = {
        "daily": [
            # Codex recomputed slightly lower; Claude Code's logs are gone.
            _tool_row("2026-07-01", {"Codex": 99_400_000, "Claude Code": 0}, cost=9.94)
        ],
        "totals": {},
    }
    collector._merge_daily_history(fresh, previous, recalibrating=True)
    row = fresh["daily"][0]
    assert row["tools"]["Codex"] == 99_400_000, row
    assert row["tools"]["Claude Code"] == 180_000_000, row
    assert row["total_tokens"] == 279_400_000, row
    # Cost follows the tokens that were kept: Claude Code's prorated 18.0 from
    # the stored row plus Codex's 9.94 from the fresh one.
    assert abs(row["cost"] - 27.94) < 0.01, row["cost"]


def test_recalibration_will_not_erase_a_vanished_recalibrated_tool() -> None:
    """A recalibration may correct a measurement, never erase one."""
    previous = {"daily": [_tool_row("2026-07-01", {"Codex": 100_000_000})]}
    fresh = {"daily": [_tool_row("2026-07-01", {"Codex": 0})], "totals": {}}
    collector._merge_daily_history(fresh, previous, recalibrating=True)
    assert fresh["daily"][0]["tools"]["Codex"] == 100_000_000, fresh["daily"][0]


def test_recalibration_lets_the_recalibrated_tool_rise_too() -> None:
    previous = {"daily": [_tool_row("2026-07-01", {"Codex": 50_000_000})]}
    fresh = {"daily": [_tool_row("2026-07-01", {"Codex": 70_000_000})], "totals": {}}
    collector._merge_daily_history(fresh, previous, recalibrating=True)
    assert fresh["daily"][0]["tools"]["Codex"] == 70_000_000, fresh["daily"][0]


def test_codex_accounting_revision_of_snapshot() -> None:
    assert collector.codex_accounting_revision({}) is None
    # No Codex records -> nothing to recalibrate.
    assert collector.codex_accounting_revision(
        {"sources": {"Codex": {"status": "missing", "records": 0}}}
    ) is None
    # Written before the field existed -> the legacy revision.
    assert collector.codex_accounting_revision(
        {"sources": {"Codex": {"status": "ok", "records": 12}}}
    ) == collector.LEGACY_CODEX_ACCOUNTING_REVISION
    assert collector.codex_accounting_revision(
        {"sources": {"Codex": {"status": "ok", "records": 12, "accounting_revision": 8}}}
    ) == 8


def test_only_a_healthy_codex_read_may_replace_history() -> None:
    """A degraded scan must not be mistaken for a correction."""
    healthy = {
        "status": "ok",
        "records": 5,
        "accounting_revision": collector.CODEX_ACCOUNTING_REVISION,
    }
    assert collector._codex_collection_is_healthy(healthy)
    assert not collector._codex_collection_is_healthy({**healthy, "status": "missing"})
    assert not collector._codex_collection_is_healthy({**healthy, "records": 0})
    assert not collector._codex_collection_is_healthy({**healthy, "accounting_revision": 5})
    assert not collector._codex_collection_is_healthy(
        {"status": "fallback_threads", "records": 3, "accounting_revision": 8}
    )


def _codex_record(date: str, tokens: int) -> dict:
    usage = collector.empty_usage()
    usage["input_tokens"] = tokens
    usage["total_tokens"] = tokens
    return {
        "date": date,
        "timestamp": f"{date}T10:00:00+08:00",
        "tool": "Codex",
        "model": "gpt-5.4",
        "usage": usage,
        "source": "codex-rollout",
    }


def _collect_all_with(previous: dict, codex_meta: dict, codex_records: list[dict],
                      stale_cache_revision: int | None = None) -> dict:
    """Run collect_all against a stubbed environment (no disk, no real logs)."""
    saved = (
        collector.collect_codex,
        collector.collect_claude_code,
        collector.collect_cc_switch_proxy,
        collector.load_cache_state,
        collector.save_cache,
        collector.load_snapshot_safe,
    )
    collector.collect_codex = lambda cache, live, modified_since=None, **kwargs: (
        list(codex_records), dict(codex_meta)
    )
    collector.collect_claude_code = lambda cache, live, modified_since=None, **kwargs: (
        [], {"status": "missing", "files": 0, "records": 0}
    )
    collector.collect_cc_switch_proxy = lambda database=None: (
        [], {"status": "missing_db", "files": 0, "records": 0}
    )
    collector.load_cache_state = lambda: (
        {"version": collector.CACHE_VERSION, "files": {}}, stale_cache_revision
    )
    collector.save_cache = lambda cache: None
    collector.load_snapshot_safe = lambda: previous
    try:
        return collector.collect_all(
            {"history_days": 180, "include_agent_host_estimates": False, "include_workbuddy": False}
        )
    finally:
        (
            collector.collect_codex,
            collector.collect_claude_code,
            collector.collect_cc_switch_proxy,
            collector.load_cache_state,
            collector.save_cache,
            collector.load_snapshot_safe,
        ) = saved


_HEALTHY_CODEX_META = {
    "status": "ok",
    "files": 1,
    "records": 1,
    "accounting_revision": collector.CODEX_ACCOUNTING_REVISION,
}


def test_collect_all_recalibrates_history_on_a_revision_bump() -> None:
    previous = {
        "daily": [_row("2026-07-01", 200_000_000)],
        # No accounting_revision key: written before the field existed.
        "sources": {"Codex": {"status": "ok", "records": 40}},
    }
    result = _collect_all_with(
        previous, _HEALTHY_CODEX_META, [_codex_record("2026-07-01", 150_000_000)]
    )
    by_date = {r["date"]: r["total_tokens"] for r in result["daily"]}
    assert by_date["2026-07-01"] == 150_000_000, by_date
    assert result["sources"]["Codex"]["recalibrated_from_revision"] == (
        collector.LEGACY_CODEX_ACCOUNTING_REVISION
    ), result["sources"]["Codex"]


def test_collect_all_keeps_the_monotonic_guard_after_recalibration() -> None:
    """Once the stored snapshot is current, erosion protection is back on."""
    previous = {
        "daily": [_row("2026-07-01", 200_000_000)],
        "sources": {
            "Codex": {
                "status": "ok",
                "records": 40,
                "accounting_revision": collector.CODEX_ACCOUNTING_REVISION,
            }
        },
    }
    result = _collect_all_with(
        previous, _HEALTHY_CODEX_META, [_codex_record("2026-07-01", 150_000_000)]
    )
    by_date = {r["date"]: r["total_tokens"] for r in result["daily"]}
    assert by_date["2026-07-01"] == 200_000_000, by_date
    assert "recalibrated_from_revision" not in result["sources"]["Codex"]


def test_collect_all_will_not_recalibrate_from_a_degraded_read() -> None:
    """A failed Codex scan must not be mistaken for a correction."""
    previous = {
        "daily": [_row("2026-07-01", 200_000_000)],
        "sources": {"Codex": {"status": "ok", "records": 40}},
    }
    degraded = {"status": "missing", "files": 0, "records": 0,
                "accounting_revision": collector.CODEX_ACCOUNTING_REVISION}
    result = _collect_all_with(previous, degraded, [])
    by_date = {r["date"]: r["total_tokens"] for r in result["daily"]}
    assert by_date["2026-07-01"] == 200_000_000, by_date
    assert "recalibrated_from_revision" not in result["sources"]["Codex"]


def test_collect_all_recalibrates_when_only_the_cache_reveals_the_old_revision() -> None:
    """A snapshot with no Codex source still recalibrates off the stale cache."""
    previous = {"daily": [_row("2026-07-01", 200_000_000)], "sources": {}}
    result = _collect_all_with(
        previous,
        _HEALTHY_CODEX_META,
        [_codex_record("2026-07-01", 150_000_000)],
        stale_cache_revision=4,
    )
    by_date = {r["date"]: r["total_tokens"] for r in result["daily"]}
    assert by_date["2026-07-01"] == 150_000_000, by_date
    assert result["sources"]["Codex"]["recalibrated_from_revision"] == 4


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
