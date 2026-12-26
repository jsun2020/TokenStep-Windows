# -*- coding: utf-8 -*-
"""Export / import / monthly-yearly statistics. Self-contained runner."""
from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tokenstep import devices, paths  # noqa: E402


def _use_computer(tmp: Path, name: str) -> None:
    """Point the app's data folder at a separate simulated computer."""
    paths.ROOT = tmp / name
    paths.CONFIG_DIR = paths.ROOT / "config"


def _snapshot(*rows: tuple[str, int]) -> dict:
    return {
        "generated_at": "2026-12-01T10:00:00+08:00",
        "daily": [
            {"date": d, "tools": {"Codex": n, "Cursor": 0}, "total_tokens": n, "cost": 1.0}
            for d, n in rows
        ],
    }


def _export_from(tmp: Path, name: str, snapshot: dict) -> Path:
    _use_computer(tmp, name)
    out = tmp / f"{name}.json"
    devices.export_usage(snapshot, out)
    return out


def test_two_computers_add_up_and_reimport_does_not_double(tmp: Path) -> None:
    other = _export_from(tmp, "b", _snapshot(("2026-11-30", 50), ("2026-12-01", 70)))
    _use_computer(tmp, "a")
    local = _snapshot(("2026-12-01", 40))
    devices.import_usage(other)
    devices.import_usage(other)
    stats = devices.statistics(local, goal=100)
    assert [(m["period"], m["tokens"]) for m in stats["months"]] == [
        ("2026-12", 110), ("2026-11", 50)
    ]
    december = stats["months"][0]
    # 40 + 70 reaches the goal only together; one calendar day, counted once.
    assert (december["active_days"], december["goal_days"]) == (1, 1)
    assert stats["years"][0]["tokens"] == 160
    assert stats["years"][0]["tools"] == {"Codex": 160}


def test_years_are_separated(tmp: Path) -> None:
    _use_computer(tmp, "a")
    stats = devices.statistics(_snapshot(("2025-12-31", 1), ("2026-01-01", 2)), goal=100)
    assert [(y["period"], y["tokens"]) for y in stats["years"]] == [("2026", 2), ("2025", 1)]


def test_older_export_never_lowers_a_day(tmp: Path) -> None:
    old = _export_from(tmp, "b", _snapshot(("2026-12-01", 10)))
    old_copy = tmp / "old.json"
    old_copy.write_bytes(old.read_bytes())
    new = _export_from(tmp, "b", _snapshot(("2026-12-01", 90)))
    _use_computer(tmp, "a")
    devices.import_usage(new)
    devices.import_usage(old_copy)
    assert devices.imported_devices()[0]["daily"][0]["total_tokens"] == 90


def test_round_trip_ignores_own_data(tmp: Path) -> None:
    a_file = _export_from(tmp, "a", _snapshot(("2026-12-01", 40)))
    _use_computer(tmp, "b")
    devices.import_usage(a_file)
    # B passes A's data back inside its own export.
    b_file = _export_from(tmp, "b", _snapshot(("2026-12-01", 7)))
    _use_computer(tmp, "a")
    assert len(devices.import_usage(b_file)) == 1
    stats = devices.statistics(_snapshot(("2026-12-01", 40)), goal=100)
    assert stats["months"][0]["tokens"] == 47


def test_bad_files_import_nothing(tmp: Path) -> None:
    good = json.loads(_export_from(tmp, "b", _snapshot(("2026-12-01", 5))).read_text("utf-8"))
    _use_computer(tmp, "a")

    def rejected(payload) -> bool:
        path = tmp / "bad.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        try:
            devices.import_usage(path)
        except devices.ImportDataError:
            return True
        return False

    entry = good["devices"][0]
    row = entry["daily"][0]
    assert rejected({"format": "other"})
    assert rejected({**good, "devices": [{**entry, "device_id": "..\\..\\evil"}]})
    for broken in ({"date": "12/01"}, {"total_tokens": -1}, {"cost": float("nan")}):
        second = {**entry, "device_id": "f" * 32, "daily": [{**row, **broken}]}
        # A valid first device must not be written when a later one is broken.
        assert rejected({**good, "devices": [entry, second]})
    assert devices.imported_devices() == []


def test_copied_config_gets_a_new_device_id(tmp: Path) -> None:
    _use_computer(tmp, "a")
    first = devices.device_identity()
    assert devices.device_identity()["device_id"] == first["device_id"]
    path = paths.CONFIG_DIR / "device.json"
    path.write_text(json.dumps({**first, "machine": "another-pc"}), encoding="utf-8")
    assert devices.device_identity()["device_id"] != first["device_id"]


def test_remove_device_and_csv(tmp: Path) -> None:
    other = _export_from(tmp, "b", _snapshot(("2026-12-01", 5)))
    _use_computer(tmp, "a")
    device_id = devices.import_usage(other)[0]["device_id"]
    report = tmp / "r.csv"
    devices.export_report_csv(devices.statistics(_snapshot(("2026-12-01", 1)), 100), report)
    text = report.read_text("utf-8-sig")
    assert "年度,2026,6," in text and "月度,2026-12,6," in text
    assert not devices.remove_device("../x")
    assert devices.remove_device(device_id)
    assert devices.imported_devices() == []


def _run() -> int:
    tests = [
        (n, f) for n, f in sorted(globals().items())
        if n.startswith("test_") and callable(f)
    ]
    failed = 0
    original = (paths.ROOT, paths.CONFIG_DIR)
    for name, fn in tests:
        try:
            if "tmp" in inspect.signature(fn).parameters:
                with tempfile.TemporaryDirectory() as d:
                    fn(tmp=Path(d))
            else:
                fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc!r}")
        finally:
            paths.ROOT, paths.CONFIG_DIR = original
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
