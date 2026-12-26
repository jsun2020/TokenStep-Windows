# -*- coding: utf-8 -*-
"""Export / import daily usage so several computers can be added up.

Merge rules (they make importing safe to repeat, in any order):
  * every computer has its own ``device_id``; data is stored per device,
  * for one device and date the row with the larger total wins (never added),
  * rows of different devices are added together,
  * this computer's own entry inside an imported file is ignored.

Imported data lives in %APPDATA%\\TokenStep\\devices and is never written into
usage.json, so the local snapshot stays "this computer only".
Only dates, tool names, token counts and estimated cost are exchanged.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import platform
import re
import uuid
from pathlib import Path
from typing import Any

from . import paths

FORMAT = "tokenstep-usage"
FORMAT_VERSION = 1
MAX_IMPORT_BYTES = 20 * 1024 * 1024

_DEVICE_ID = re.compile(r"^[0-9a-f]{32}$")


class ImportDataError(Exception):
    """The file cannot be imported; the message is shown to the user."""


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> Any:
    # utf-8-sig: tolerate a BOM added by an editor on the way between computers.
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _machine_guid() -> str:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography"
        ) as key:
            return str(winreg.QueryValueEx(key, "MachineGuid")[0])
    except Exception:
        return platform.node()


def device_identity() -> dict[str, str]:
    """Stable id of this computer, created on first use.

    A new id is issued when the file was copied from another machine (different
    MachineGuid); otherwise two computers would overwrite each other on import.
    """
    path = paths.CONFIG_DIR / "device.json"
    machine = str(uuid.uuid5(uuid.NAMESPACE_OID, _machine_guid()))
    try:
        stored = _read_json(path)
        if stored["machine"] == machine and _DEVICE_ID.match(stored["device_id"]):
            return stored
    except (OSError, ValueError, KeyError, TypeError):
        pass
    identity = {
        "device_id": uuid.uuid4().hex,
        "device_name": platform.node() or "Windows",
        "machine": machine,
    }
    _write_json(path, identity)
    return identity


# -- validation ------------------------------------------------------------


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ImportDataError("文件里有无法识别的数字，未导入任何数据。")
    if not math.isfinite(value) or value < 0:
        raise ImportDataError("文件里有负数或无效数字，未导入任何数据。")
    return int(value)


def _clean_row(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict) or not isinstance(row.get("tools", {}), dict):
        raise ImportDataError("文件里的按天数据格式不对，未导入任何数据。")
    try:
        date = dt.date.fromisoformat(row.get("date")).isoformat()
    except (TypeError, ValueError):
        raise ImportDataError("文件里有无效日期，未导入任何数据。") from None
    cost = row.get("cost", 0.0)
    _count(cost)
    tools = {str(k)[:80]: _count(v) for k, v in row.get("tools", {}).items()}
    return {
        "date": date,
        "tools": {k: v for k, v in tools.items() if v},
        "total_tokens": _count(row.get("total_tokens", 0)),
        "cost": round(float(cost), 4),
    }


def _clean_device(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict) or not isinstance(entry.get("daily"), list):
        raise ImportDataError("文件里的设备数据格式不对，未导入任何数据。")
    device_id = entry.get("device_id")
    # The id becomes a file name, so it must not be able to leave the folder.
    if not isinstance(device_id, str) or not _DEVICE_ID.match(device_id):
        raise ImportDataError("文件里的设备 ID 无效，未导入任何数据。")
    return {
        "device_id": device_id,
        "device_name": str(entry.get("device_name") or device_id[:8])[:80],
        "exported_at": str(entry.get("exported_at") or "")[:40],
        "daily": _merge_rows([], [_clean_row(r) for r in entry["daily"]]),
    }


def _merge_rows(
    old: list[dict[str, Any]], new: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Same device: per date keep the larger reading (ties go to the newer)."""
    by_date = {r["date"]: r for r in old}
    for row in new:
        kept = by_date.get(row["date"])
        if kept is None or row["total_tokens"] >= kept["total_tokens"]:
            by_date[row["date"]] = row
    return [by_date[d] for d in sorted(by_date)]


# -- storage ---------------------------------------------------------------


def _devices_dir() -> Path:
    return paths.ROOT / "devices"


def imported_devices() -> list[dict[str, Any]]:
    """Other computers' data. A damaged file is skipped, not fatal."""
    own = device_identity()["device_id"]
    result = []
    for path in sorted(_devices_dir().glob("*.json")):
        try:
            entry = _clean_device(_read_json(path))
        except (OSError, ValueError, ImportDataError):
            continue
        if entry["device_id"] != own:
            result.append(entry)
    return result


def local_device(snapshot: dict[str, Any]) -> dict[str, Any]:
    identity = device_identity()
    return {
        "device_id": identity["device_id"],
        "device_name": identity["device_name"],
        "exported_at": snapshot.get("generated_at") or "",
        "daily": [_clean_row(r) for r in snapshot.get("daily") or []],
    }


def export_usage(snapshot: dict[str, Any], path: str | Path) -> int:
    """Write this computer plus everything it has imported. Returns device count.

    Passing imported devices along is safe because import merges by device id.
    """
    devices = [local_device(snapshot), *imported_devices()]
    _write_json(
        Path(path),
        {
            "format": FORMAT,
            "format_version": FORMAT_VERSION,
            "exported_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "devices": devices,
        },
    )
    return len(devices)


def import_usage(path: str | Path) -> list[dict[str, Any]]:
    """Merge an export file. Returns one summary per device actually imported.

    The whole file is validated before anything is written.
    """
    path = Path(path)
    try:
        if path.stat().st_size > MAX_IMPORT_BYTES:
            raise ImportDataError("文件超过 20 MB，不像是 TokenStep 导出文件。")
        payload = _read_json(path)
    except OSError as exc:
        raise ImportDataError(f"读不到文件：{exc}") from None
    except ValueError:
        raise ImportDataError("文件不是有效的 JSON。") from None
    if not isinstance(payload, dict) or payload.get("format") != FORMAT:
        raise ImportDataError("这不是 TokenStep 导出文件。")
    if payload.get("format_version") != FORMAT_VERSION:
        raise ImportDataError("导出文件版本不支持，请把两台电脑的 TokenStep 升级到同一版本。")
    if not isinstance(payload.get("devices"), list):
        raise ImportDataError("文件里没有设备数据。")

    incoming = [_clean_device(d) for d in payload["devices"]]
    own = device_identity()["device_id"]
    stored = {d["device_id"]: d for d in imported_devices()}
    summaries = []
    for entry in incoming:
        device_id = entry["device_id"]
        if device_id == own:
            continue
        previous = stored.get(device_id)
        if previous:
            entry["daily"] = _merge_rows(previous["daily"], entry["daily"])
            entry["exported_at"] = max(previous["exported_at"], entry["exported_at"])
        stored[device_id] = entry
        _write_json(_devices_dir() / f"{device_id}.json", entry)
        summaries.append(
            {
                "device_id": device_id,
                "device_name": entry["device_name"],
                "days": len(entry["daily"]),
                "tokens": sum(r["total_tokens"] for r in entry["daily"]),
                "is_new": previous is None,
            }
        )
    return summaries


def remove_device(device_id: str) -> bool:
    if not _DEVICE_ID.match(device_id):
        return False
    path = _devices_dir() / f"{device_id}.json"
    if not path.exists():
        return False
    path.unlink()
    return True


# -- statistics ------------------------------------------------------------


def _period_rows(
    devices: list[dict[str, Any]], key_length: int, goal: int
) -> list[dict[str, Any]]:
    """Group by month (key_length=7) or year (4), newest first."""
    days: dict[str, dict[str, Any]] = {}
    periods: dict[str, dict[str, Any]] = {}

    def period(date: str) -> dict[str, Any]:
        key = date[:key_length]
        return periods.setdefault(
            key,
            {
                "period": key, "tokens": 0, "cost": 0.0, "active_days": 0,
                "goal_days": 0, "peak_date": "", "peak_tokens": 0,
                "tools": {}, "devices": {},
            },
        )

    for device in devices:
        for row in device["daily"]:
            item = period(row["date"])
            item["tokens"] += row["total_tokens"]
            item["cost"] += row["cost"]
            device_id = device["device_id"]
            item["devices"][device_id] = (
                item["devices"].get(device_id, 0) + row["total_tokens"]
            )
            for tool, tokens in row["tools"].items():
                item["tools"][tool] = item["tools"].get(tool, 0) + tokens
            day = days.setdefault(row["date"], {"tokens": 0})
            day["tokens"] += row["total_tokens"]

    # Day-based figures use the all-device total of that date.
    for date in sorted(days):
        tokens = days[date]["tokens"]
        item = period(date)
        item["active_days"] += tokens > 0
        item["goal_days"] += tokens >= goal
        if tokens > item["peak_tokens"]:
            item["peak_date"], item["peak_tokens"] = date, tokens

    for item in periods.values():
        item["cost"] = round(item["cost"], 2)
        item["daily_average"] = (
            item["tokens"] // item["active_days"] if item["active_days"] else 0
        )
    return [periods[k] for k in sorted(periods, reverse=True)]


def statistics(snapshot: dict[str, Any], goal: int) -> dict[str, Any]:
    """Monthly and yearly totals over this computer and all imported ones."""
    local = local_device(snapshot)
    devices = [local, *imported_devices()]
    return {
        "devices": [
            {
                "device_id": d["device_id"],
                "device_name": d["device_name"],
                "local": d is local,
                "exported_at": d["exported_at"],
                "tokens": sum(r["total_tokens"] for r in d["daily"]),
                "first_date": d["daily"][0]["date"] if d["daily"] else "",
                "last_date": d["daily"][-1]["date"] if d["daily"] else "",
            }
            for d in devices
        ],
        "months": _period_rows(devices, 7, goal),
        "years": _period_rows(devices, 4, goal),
    }


def export_report_csv(stats: dict[str, Any], path: str | Path) -> None:
    """Monthly and yearly table for Excel (BOM so Chinese headers display)."""
    devices = stats["devices"]
    tools = sorted({t for p in stats["years"] for t in p["tools"]})

    def safe(text: str) -> str:
        # Names come from imported files: keep Excel from reading a formula.
        return "'" + text if text.startswith(("=", "+", "-", "@")) else text

    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["类型", "周期", "总Token", "预估成本USD", "活跃天数", "达标天数",
             "活跃日均", "峰值日期", "峰值Token"]
            + [safe(f"工具:{t}") for t in tools]
            + [safe(f"设备:{d['device_name']} ({d['device_id'][:6]})") for d in devices]
        )
        for kind, rows in (("年度", stats["years"]), ("月度", stats["months"])):
            for p in rows:
                writer.writerow(
                    [kind, p["period"], p["tokens"], p["cost"], p["active_days"],
                     p["goal_days"], p["daily_average"], p["peak_date"], p["peak_tokens"]]
                    + [p["tools"].get(t, 0) for t in tools]
                    + [p["devices"].get(d["device_id"], 0) for d in devices]
                )
