# -*- coding: utf-8 -*-
"""Refresh cadence policy that keeps the background tray cheap.

Port of the macOS 0.1.48 EnergyRefreshPolicy. The user's "refresh interval"
setting is treated as a *freshness target* rather than a promise to re-read
every log on that cadence: opening the dashboard refreshes when the snapshot is
older than the requested interval, while the unattended background loop is
floored at 15 minutes on AC power and 30 minutes on battery or battery saver.

The Windows power state is read through GetSystemPowerStatus, the direct
equivalent of the IOKit power-source query the macOS build uses.
"""
from __future__ import annotations

import ctypes
import datetime as dt

AC = "ac"
BATTERY = "battery"

AC_BACKGROUND_FLOOR_SECONDS = 15 * 60
BATTERY_BACKGROUND_FLOOR_SECONDS = 30 * 60
MAXIMUM_FOREGROUND_TICK_SECONDS = 60
MINIMUM_AUTOMATIC_RETRY_TTL_SECONDS = 60


def background_interval(
    requested_seconds: int, power_source: str, low_power_mode: bool
) -> int | None:
    """Seconds to wait between unattended collections, or None for manual mode.

    Never shorter than the power-dependent floor -- a user asking for a snappier
    reading is asking about what they see when they look, not about how often a
    background process should wake the disk.
    """
    if requested_seconds <= 0:
        return None
    floor = (
        BATTERY_BACKGROUND_FLOOR_SECONDS
        if power_source == BATTERY or low_power_mode
        else AC_BACKGROUND_FLOOR_SECONDS
    )
    return max(requested_seconds, floor)


def should_refresh_for_foreground(
    generated_at: dt.datetime | None, requested_seconds: int, now: dt.datetime
) -> bool:
    """True when a snapshot the user is about to look at is past its freshness target."""
    if requested_seconds <= 0:
        return False
    if generated_at is None:
        return True
    return (now - generated_at).total_seconds() >= requested_seconds


def foreground_tick_interval(requested_seconds: int) -> int | None:
    if requested_seconds <= 0:
        return None
    return min(requested_seconds, MAXIMUM_FOREGROUND_TICK_SECONDS)


def automatic_retry_ttl(requested_seconds: int) -> float:
    return float(max(MINIMUM_AUTOMATIC_RETRY_TTL_SECONDS, max(0, requested_seconds)))


# ---------------------------------------------------------------------------
# Windows power state
# ---------------------------------------------------------------------------


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


_AC_LINE_OFFLINE = 0
_BATTERY_FLAG_NO_SYSTEM_BATTERY = 128
_SYSTEM_STATUS_BATTERY_SAVER_ON = 1


def _read_power_status() -> _SystemPowerStatus | None:
    try:
        status = _SystemPowerStatus()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            return None
        return status
    except Exception:
        return None


def power_source() -> str:
    """AC unless Windows positively reports running on battery.

    Unknown (255) and "no system battery" both mean a desktop or a machine that
    will not tell us; matching macOS, the benefit of the doubt goes to AC so an
    unreadable power state never doubles a desktop user's refresh interval.
    """
    status = _read_power_status()
    if status is None:
        return AC
    if status.BatteryFlag == _BATTERY_FLAG_NO_SYSTEM_BATTERY:
        return AC
    return BATTERY if status.ACLineStatus == _AC_LINE_OFFLINE else AC


def low_power_mode_enabled() -> bool:
    """True when Windows battery saver is on (the isLowPowerModeEnabled analogue)."""
    status = _read_power_status()
    if status is None:
        return False
    return bool(status.SystemStatusFlag & _SYSTEM_STATUS_BATTERY_SAVER_ON)


def describe() -> str:
    """One-line power summary for logs and the settings dialog."""
    source = power_source()
    saver = low_power_mode_enabled()
    floor = background_interval(60, source, saver) or 0
    label = "电池" if source == BATTERY else "接电"
    if saver:
        label += " · 节电模式"
    return f"{label} · 后台最低 {floor // 60} 分钟"
