# -*- coding: utf-8 -*-
"""Tests for the background refresh cadence policy (macOS 0.1.48 parity).

The refresh interval the user picks is a freshness target for what they look at;
the unattended loop is floored so a tray nobody is watching does not wake the
disk every minute.

No pytest dependency. Run with:
    python tests/test_energy_policy.py
"""
from __future__ import annotations

import datetime as dt
import inspect
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tokenstep import energy  # noqa: E402

_NOW = dt.datetime(2026, 8, 7, 12, 0, 0, tzinfo=dt.timezone.utc)


def test_background_interval_is_floored_on_ac() -> None:
    # Every interval the settings dialog offers is below the AC floor.
    for requested in (60, 300, 900):
        assert energy.background_interval(requested, energy.AC, False) == 15 * 60


def test_background_interval_doubles_on_battery_or_saver() -> None:
    assert energy.background_interval(60, energy.BATTERY, False) == 30 * 60
    # Battery saver on AC counts too -- the user asked the machine to go easy.
    assert energy.background_interval(60, energy.AC, True) == 30 * 60
    assert energy.background_interval(60, energy.BATTERY, True) == 30 * 60


def test_background_interval_never_shortens_a_longer_request() -> None:
    assert energy.background_interval(3600, energy.AC, False) == 3600
    assert energy.background_interval(3600, energy.BATTERY, False) == 3600


def test_manual_mode_has_no_background_interval() -> None:
    assert energy.background_interval(0, energy.AC, False) is None
    assert energy.background_interval(-1, energy.BATTERY, True) is None


def test_foreground_refresh_follows_the_requested_freshness() -> None:
    fresh = _NOW - dt.timedelta(seconds=59)
    stale = _NOW - dt.timedelta(seconds=61)
    assert not energy.should_refresh_for_foreground(fresh, 60, _NOW)
    assert energy.should_refresh_for_foreground(stale, 60, _NOW)
    # Exactly at the boundary counts as due.
    assert energy.should_refresh_for_foreground(_NOW - dt.timedelta(seconds=60), 60, _NOW)


def test_foreground_refresh_with_no_snapshot_or_manual_mode() -> None:
    # Never collected: always refresh.
    assert energy.should_refresh_for_foreground(None, 60, _NOW)
    # Manual mode: the user refreshes by hand, opening a view must not collect.
    assert not energy.should_refresh_for_foreground(None, 0, _NOW)
    assert not energy.should_refresh_for_foreground(_NOW - dt.timedelta(days=9), 0, _NOW)


def test_foreground_tick_interval_is_capped() -> None:
    assert energy.foreground_tick_interval(900) == 60
    assert energy.foreground_tick_interval(30) == 30
    assert energy.foreground_tick_interval(0) is None


def test_automatic_retry_ttl_has_a_floor() -> None:
    assert energy.automatic_retry_ttl(0) == 60.0
    assert energy.automatic_retry_ttl(900) == 900.0


# -- Windows power state ----------------------------------------------------


class _Status:
    def __init__(self, ac_line: int, battery_flag: int = 1, status_flag: int = 0) -> None:
        self.ACLineStatus = ac_line
        self.BatteryFlag = battery_flag
        self.SystemStatusFlag = status_flag


def _with_status(status, fn):
    saved = energy._read_power_status
    energy._read_power_status = lambda: status
    try:
        return fn()
    finally:
        energy._read_power_status = saved


def test_power_source_reads_the_ac_line() -> None:
    assert _with_status(_Status(ac_line=0), energy.power_source) == energy.BATTERY
    assert _with_status(_Status(ac_line=1), energy.power_source) == energy.AC


def test_unreadable_or_batteryless_machines_count_as_ac() -> None:
    # A desktop reports "no system battery" (128) and an unknown AC line (255);
    # neither should double the refresh interval.
    assert _with_status(None, energy.power_source) == energy.AC
    assert (
        _with_status(_Status(ac_line=255, battery_flag=128), energy.power_source)
        == energy.AC
    )
    assert _with_status(_Status(ac_line=255), energy.power_source) == energy.AC


def test_battery_saver_flag_is_low_power_mode() -> None:
    assert _with_status(_Status(1, status_flag=1), energy.low_power_mode_enabled)
    assert not _with_status(_Status(1, status_flag=0), energy.low_power_mode_enabled)
    assert not _with_status(None, energy.low_power_mode_enabled)


def test_describe_reports_the_effective_floor() -> None:
    assert _with_status(_Status(ac_line=1), energy.describe) == "接电 · 后台最低 15 分钟"
    assert _with_status(_Status(ac_line=0), energy.describe) == "电池 · 后台最低 30 分钟"
    text = _with_status(_Status(ac_line=1, status_flag=1), energy.describe)
    assert "节电模式" in text and "30 分钟" in text, text


def _run() -> int:
    tests = [
        (n, f) for n, f in sorted(globals().items())
        if n.startswith("test_") and callable(f)
    ]
    failed = 0
    for name, fn in tests:
        needs_tmp = "tmp" in inspect.signature(fn).parameters
        try:
            if needs_tmp:
                with tempfile.TemporaryDirectory() as d:
                    fn(tmp=Path(d))
            else:
                fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc!r}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
