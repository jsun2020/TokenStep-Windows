# -*- coding: utf-8 -*-
"""Tests for pricing-table migration.

The live %APPDATA%\\TokenStep\\config\\pricing.json is authoritative at runtime,
so correcting a shipped default rate does nothing for an existing install unless
the live file is migrated. Migration must still respect edits the user made.

No pytest dependency. Run with:
    python tests/test_pricing_migration.py
"""
from __future__ import annotations

import inspect
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tokenstep import collector  # noqa: E402

_LEGACY_OPUS = {
    "input_usd_per_1m": 15.0,
    "output_usd_per_1m": 75.0,
    "cache_creation_usd_per_1m": 18.75,
    "cache_read_usd_per_1m": 1.5,
}


def test_default_opus_rates_are_the_corrected_ones() -> None:
    opus = collector.DEFAULT_PRICING["models"]["claude-opus"]
    assert opus["input_usd_per_1m"] == 5.0, opus
    assert opus["output_usd_per_1m"] == 25.0, opus
    assert opus["cache_creation_usd_per_1m"] == 6.25, opus
    assert opus["cache_read_usd_per_1m"] == 0.5, opus


def test_untouched_legacy_rates_are_migrated() -> None:
    table = {"revision": 1, "models": {"claude-opus": dict(_LEGACY_OPUS)}}
    migrated, changed = collector.migrate_pricing_table(table)
    assert changed
    assert migrated["revision"] == collector.PRICING_REVISION
    assert migrated["models"]["claude-opus"] == collector.DEFAULT_PRICING["models"]["claude-opus"]
    # A file with no revision key at all is treated as revision 1.
    migrated, changed = collector.migrate_pricing_table({"models": {"claude-opus": dict(_LEGACY_OPUS)}})
    assert changed and migrated["models"]["claude-opus"]["output_usd_per_1m"] == 25.0


def test_user_edited_rates_are_left_alone() -> None:
    edited = {**_LEGACY_OPUS, "output_usd_per_1m": 60.0}
    table = {"revision": 1, "models": {"claude-opus": edited}}
    migrated, changed = collector.migrate_pricing_table(table)
    assert changed  # the revision stamp still moves forward
    assert migrated["models"]["claude-opus"] == edited, migrated["models"]
    assert migrated["revision"] == collector.PRICING_REVISION


def test_current_revision_is_a_no_op() -> None:
    table = {"revision": collector.PRICING_REVISION, "models": {"claude-opus": dict(_LEGACY_OPUS)}}
    migrated, changed = collector.migrate_pricing_table(table)
    assert not changed
    assert migrated["models"]["claude-opus"] == _LEGACY_OPUS


def test_ensure_pricing_file_writes_and_migrates(tmp: Path) -> None:
    target = tmp / "config" / "pricing.json"
    original_path = collector.paths.PRICING_JSON
    original_ensure = collector.paths.ensure_dirs
    try:
        collector.paths.PRICING_JSON = target  # type: ignore[assignment]
        collector.paths.ensure_dirs = lambda: target.parent.mkdir(  # type: ignore[assignment]
            parents=True, exist_ok=True
        )

        # First run writes the current defaults.
        collector.ensure_pricing_file()
        written = json.loads(target.read_text(encoding="utf-8"))
        assert written["revision"] == collector.PRICING_REVISION
        assert written["models"]["claude-opus"]["output_usd_per_1m"] == 25.0

        # An existing legacy file is migrated in place.
        target.write_text(
            json.dumps({"revision": 1, "models": {"claude-opus": dict(_LEGACY_OPUS)}}),
            encoding="utf-8",
        )
        collector.ensure_pricing_file()
        migrated = json.loads(target.read_text(encoding="utf-8"))
        assert migrated["models"]["claude-opus"]["output_usd_per_1m"] == 25.0, migrated

        # Estimating a cost now uses the corrected rates.
        usage = collector.empty_usage()
        usage["input_tokens"] = 1_000_000
        usage["output_tokens"] = 1_000_000
        usage["total_tokens"] = 2_000_000
        cost = collector.estimate_cost(usage, "Claude Code", "claude-opus-4-1", migrated)
        assert abs(cost - 30.0) < 1e-6, cost
    finally:
        collector.paths.PRICING_JSON = original_path  # type: ignore[assignment]
        collector.paths.ensure_dirs = original_ensure  # type: ignore[assignment]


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
