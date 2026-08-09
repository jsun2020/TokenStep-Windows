# -*- coding: utf-8 -*-
"""Tests for repointing a stale autostart entry (v0.1.49 onedir move).

The Run key stores an absolute path to the exe. v0.1.49 moved that exe from
dist\\TokenStep.exe to dist\\TokenStep\\TokenStep.exe, and users relocate portable
folders anyway, so an existing entry can point at a copy that no longer exists --
or at an older copy that still writes the usage snapshot.

These exercise the decision logic only; they never touch the real registry.

No pytest dependency. Run with:
    python tests/test_autostart.py
"""
from __future__ import annotations

import inspect
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tokenstep import autostart  # noqa: E402


class _Monkey:
    def __init__(self) -> None:
        self._undo = []

    def setattr(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self):
        for obj, name, old in reversed(self._undo):
            setattr(obj, name, old)
        self._undo.clear()


def _harness(stored: str | None, desired: str):
    """Stub the registry read/write; return (monkey, writes list)."""
    monkey = _Monkey()
    writes: list[bool] = []
    monkey.setattr(autostart, "stored_command", lambda: stored)
    monkey.setattr(autostart, "_launch_command", lambda: desired)
    monkey.setattr(autostart, "set_enabled", lambda enable: writes.append(enable))
    return monkey, writes


def test_stale_entry_is_repointed() -> None:
    old = r'"C:\app\dist\TokenStep.exe"'
    new = r'"C:\app\dist\TokenStep\TokenStep.exe"'
    monkey, writes = _harness(stored=old, desired=new)
    try:
        assert autostart.refresh_if_stale() is True
        assert writes == [True], "a stale entry must be rewritten exactly once"
    finally:
        monkey.undo()


def test_matching_entry_is_left_alone() -> None:
    same = r'"C:\app\dist\TokenStep\TokenStep.exe"'
    monkey, writes = _harness(stored=same, desired=same)
    try:
        assert autostart.refresh_if_stale() is False
        assert writes == [], "an already-correct entry must not be rewritten"
    finally:
        monkey.undo()


def test_disabled_autostart_is_not_silently_enabled() -> None:
    # The user turning autostart off is a decision, not a stale value. Startup
    # must never re-enable it on their behalf.
    monkey, writes = _harness(stored=None, desired=r'"C:\app\TokenStep.exe"')
    try:
        assert autostart.refresh_if_stale() is False
        assert writes == [], "must not enable autostart the user disabled"
    finally:
        monkey.undo()


def test_registry_failure_is_not_fatal() -> None:
    def boom(enable):
        raise OSError("registry unavailable")

    monkey = _Monkey()
    monkey.setattr(autostart, "stored_command", lambda: r'"C:\old\TokenStep.exe"')
    monkey.setattr(autostart, "_launch_command", lambda: r'"C:\new\TokenStep.exe"')
    monkey.setattr(autostart, "set_enabled", boom)
    try:
        assert autostart.refresh_if_stale() is False
    finally:
        monkey.undo()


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
