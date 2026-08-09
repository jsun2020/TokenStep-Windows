# -*- coding: utf-8 -*-
"""Self-contained tests for the auto-updater pure logic.

No pytest dependency (the project ships dependency-light): run directly with
    python -m tests.test_updater
or
    python tests/test_updater.py
Exits non-zero on the first failed assertion.
"""
from __future__ import annotations

import hashlib
import io
import os
import sys
import zipfile
from pathlib import Path

# Allow running as a bare script (python tests/test_updater.py).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tokenstep import updater  # noqa: E402


def test_version_compare() -> None:
    assert updater.is_newer("0.1.15", "0.1.14")
    assert updater.is_newer("0.2.0", "0.1.99")
    assert not updater.is_newer("0.1.14", "0.1.14")
    assert not updater.is_newer("0.1.13", "0.1.14")
    # v-prefix and noise tolerated.
    assert updater.is_newer("v0.1.15", "0.1.14")


def test_windows_asset_detection() -> None:
    assert updater._is_windows_asset("TokenStep-0.1.15-win64.zip")
    assert updater._is_windows_asset("Setup.exe")
    assert updater._is_windows_asset("installer.msi")
    # A bare zip without a Windows marker must NOT match (mac release zip).
    assert not updater._is_windows_asset("TokenStep-0.1.15.zip")
    assert not updater._is_windows_asset("TokenStep-0.1.15.dmg")


def test_sha256_parsing_with_asset_name() -> None:
    digest = "a" * 64
    notes = f"""## TokenStep for Windows v0.1.15

### SHA-256
```
{digest}  TokenStep-0.1.15-win64.zip
```
"""
    got = updater.sha256_for_asset(notes, "TokenStep-0.1.15-win64.zip")
    assert got == digest, got


def test_sha256_single_digest_fallback() -> None:
    digest = "b" * 64
    notes = f"checksum: {digest}"
    # No asset name on a matching line, but exactly one digest in the notes.
    assert updater.sha256_for_asset(notes, "whatever.zip") == digest


def test_sha256_absent_returns_none() -> None:
    assert updater.sha256_for_asset("no checksum here", "x.zip") is None
    assert updater.sha256_for_asset("", "x.zip") is None
    # Two digests, neither tied to the asset name -> ambiguous -> None.
    notes = f"{'c' * 64}\n{'d' * 64}"
    assert updater.sha256_for_asset(notes, "x.zip") is None


def test_verify_asset(tmp: Path) -> None:
    payload = b"hello tokenstep"
    f = tmp / "pkg.zip"
    f.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()

    # Matching checksum passes.
    updater.verify_asset(f, {"asset_sha256": sha}, require_verified=True)
    # No checksum published -> skipped (no raise), even when verification required.
    updater.verify_asset(f, {}, require_verified=True)
    # Mismatch always raises.
    try:
        updater.verify_asset(f, {"asset_sha256": "f" * 64}, require_verified=False)
    except updater.UpdateError:
        pass
    else:
        raise AssertionError("mismatched sha256 should raise UpdateError")


def test_extract_new_app_brings_the_whole_runtime(tmp: Path, monkeypatch) -> None:
    # The release zip stages the app folder beside the README. Extraction must
    # return a directory holding BOTH the exe and its _internal runtime -- an exe
    # alone would be paired with the old version's _internal and fail to start.
    monkeypatch_updates_dir(tmp)
    zip_path = tmp / "TokenStep-0.1.49-win64.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("TokenStep/TokenStep.exe", b"MZnewbinary")
        zf.writestr("TokenStep/_internal/base_library.zip", b"runtime")
        zf.writestr("TokenStep/_internal/tokenstep/collector.pyc", b"code")
        zf.writestr("README.md", b"readme")
    out = updater.extract_new_app(zip_path)
    assert out.is_dir()
    assert (out / "TokenStep.exe").read_bytes() == b"MZnewbinary"
    assert (out / "_internal" / "base_library.zip").read_bytes() == b"runtime"
    assert (out / "_internal" / "tokenstep" / "collector.pyc").exists()
    # The README sits outside the app folder and must not be dragged in.
    assert not (out / "README.md").exists()


def test_extract_handles_backslash_zip_entries(tmp: Path) -> None:
    # LL-032: PowerShell Compress-Archive and .NET ZipFile write BACKSLASH entry
    # separators on Windows, which broke path matching in past projects. This is
    # an end-to-end guard that such an archive still installs.
    #
    # Note on what this does NOT prove: CPython's ZipInfo rewrites os.sep to "/"
    # when *reading* on Windows, so updater._zip_name is already redundant here
    # (breaking it does not fail this test). It is kept as cheap insurance for
    # non-Windows hosts, where os.sep is "/" and backslashes survive verbatim.
    # The raw-bytes assertion below is what proves the fixture is genuine.
    monkeypatch_updates_dir(tmp)
    zip_path = tmp / "backslash.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        # ZipInfo's constructor rewrites os.sep to "/", so passing a backslash
        # name to writestr would silently produce a normal archive and test
        # nothing. Set .filename afterwards to get a genuine backslash entry.
        for name, data in (
            ("TokenStep\\TokenStep.exe", b"MZnewbinary"),
            ("TokenStep\\_internal\\base_library.zip", b"runtime"),
        ):
            info = zipfile.ZipInfo("placeholder")
            info.filename = name
            zf.writestr(info, data)
    # Read the archive as bytes: the stored names really do contain backslashes,
    # even though ZipFile hides that from namelist() on Windows.
    assert b"TokenStep\\TokenStep.exe" in zip_path.read_bytes(), (
        "fixture is not backslash-authored; the test would prove nothing"
    )

    out = updater.extract_new_app(zip_path)
    assert (out / "TokenStep.exe").read_bytes() == b"MZnewbinary"
    assert (out / "_internal" / "base_library.zip").read_bytes() == b"runtime"


def test_extract_rejects_zip_slip(tmp: Path) -> None:
    monkeypatch_updates_dir(tmp)
    # Start from a known state: if a previous run (or a deliberately broken guard)
    # left the escaped file behind, the assertion below must still mean something.
    escaped = tmp.parent / "escaped.txt"
    if escaped.exists():
        escaped.unlink()
    zip_path = tmp / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("TokenStep/TokenStep.exe", b"MZ")
        zf.writestr("TokenStep/../../escaped.txt", b"pwned")
    try:
        updater.extract_new_app(zip_path)
    except updater.UpdateError:
        pass
    else:
        raise AssertionError("path escaping the target dir should raise UpdateError")
    assert not (tmp.parent / "escaped.txt").exists()


def test_extract_missing_exe_raises(tmp: Path) -> None:
    monkeypatch_updates_dir(tmp)
    zip_path = tmp / "bad.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("README.md", b"no exe here")
    try:
        updater.extract_new_app(zip_path)
    except updater.UpdateError:
        pass
    else:
        raise AssertionError("missing TokenStep.exe should raise UpdateError")


def test_install_rejects_app_dir_without_exe(tmp: Path) -> None:
    # A staged folder missing the exe must be refused BEFORE the helper moves the
    # live app aside; otherwise the swap would leave no runnable app at all.
    #
    # Running from source, install_and_relaunch raises "not frozen" first -- so a
    # bare `except UpdateError` here would pass even with the check deleted. Force
    # frozen and assert the specific message, or the test is vacuous.
    monkey = _Monkey()
    monkey.setattr(updater, "is_frozen", lambda: True)
    launched: list = []
    monkey.setattr(updater.subprocess, "Popen", lambda *a, **k: launched.append(a))
    try:
        staged = tmp / "TokenStep-new"
        (staged / "_internal").mkdir(parents=True)
        try:
            updater.install_and_relaunch(staged, target_dir=tmp / "app")
        except updater.UpdateError as exc:
            assert "更新文件缺失" in str(exc), f"raised for the wrong reason: {exc}"
        else:
            raise AssertionError("staged folder without TokenStep.exe should raise")
        assert not launched, "the install helper must not be launched"

        # Control: with the exe present the same call proceeds to launch the helper.
        (staged / "TokenStep.exe").write_bytes(b"MZ")
        updater.install_and_relaunch(staged, target_dir=tmp / "app")
        assert launched, "a complete staged folder should launch the install helper"
    finally:
        monkey.undo()


def test_helper_script_shape() -> None:
    script = updater._helper_script()
    # Console-free sleep (a detached process has no console for `timeout`).
    assert "ping -n 2 127.0.0.1" in script
    assert "timeout" not in script
    # Waits, swaps the whole app folder, relaunches, self-deletes.
    assert "tasklist" in script
    assert 'move /Y "%APPDIR%" "%BACKUP%"' in script
    assert 'move /Y "%NEWDIR%" "%APPDIR%"' in script
    assert 'start "" "%APPDIR%\\TokenStep.exe"' in script
    assert 'del /Q "%~f0"' in script
    # It must never copy a lone exe over the app -- that is the stale-_internal bug.
    assert "%NEWEXE%" not in script

    # Ordering is the safety property: the old folder is renamed aside BEFORE the
    # new one moves in, and a failed install restores the backup. Without this a
    # mid-swap failure leaves no working app.
    aside = script.index('move /Y "%APPDIR%" "%BACKUP%"')
    swapin = script.index('move /Y "%NEWDIR%" "%APPDIR%"')
    assert aside < swapin, "old app must be moved aside before the new one moves in"
    assert ":rollback" in script
    assert 'move /Y "%BACKUP%" "%APPDIR%"' in script
    # Cross-volume staging: `move` cannot rename a directory across volumes.
    assert "robocopy" in script
    assert "if errorlevel 8" in script
    # CRLF line endings for cmd.exe.
    assert "\r\n" in script
    # Pure ASCII (CLAUDE.md: no non-ASCII in shell literals on Windows).
    script.encode("ascii")


# -- tiny harness ----------------------------------------------------------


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


_ACTIVE_MONKEY: _Monkey | None = None


def monkeypatch_updates_dir(tmp: Path) -> None:
    assert _ACTIVE_MONKEY is not None
    _ACTIVE_MONKEY.setattr(updater.paths, "UPDATES_DIR", tmp)


def _run() -> int:
    import inspect
    import tempfile

    global _ACTIVE_MONKEY
    tests = [
        (name, fn)
        for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    failed = 0
    for name, fn in tests:
        params = inspect.signature(fn).parameters
        monkey = _Monkey()
        _ACTIVE_MONKEY = monkey
        try:
            with tempfile.TemporaryDirectory() as d:
                kwargs = {}
                if "tmp" in params:
                    kwargs["tmp"] = Path(d)
                if "monkeypatch" in params:
                    kwargs["monkeypatch"] = monkey
                fn(**kwargs)
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc!r}")
        finally:
            monkey.undo()
            _ACTIVE_MONKEY = None
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
