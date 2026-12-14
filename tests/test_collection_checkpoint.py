# -*- coding: utf-8 -*-
"""Tests for the collection checkpoint (macOS 0.1.48 energy work).

Re-reading every log costs seconds; asking the filesystem whether any log moved
costs milliseconds. The checkpoint lets an unattended refresh skip the work when
it would produce the same snapshot -- but it must never skip a refresh that
would produce a *different* one, and it must never vouch for inputs that moved
while the collection was reading them.

No pytest dependency. Run with:
    python tests/test_collection_checkpoint.py
"""
from __future__ import annotations

import inspect
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tokenstep import collector  # noqa: E402

_NOW = 1_800_000_000.0


def _state(**overrides) -> dict:
    base = {
        "schema_version": collector.COLLECTION_STATE_SCHEMA_VERSION,
        "history_days": 180,
        "retain_all_history": False,
        "timezone": "Asia/Shanghai",
        "window_day": "2026-08-07",
        "files": [["a.jsonl", 10, 1.5]],
    }
    base.update(overrides)
    return base


def _checkpoint(state: dict, age_seconds: float = 0.0) -> dict:
    return {"verified_at": _NOW - age_seconds, "state": state}


# -- skip policy ------------------------------------------------------------


def test_unchanged_inputs_skip_the_collection() -> None:
    state = _state()
    assert collector.should_skip_collection(
        force=False, has_snapshot=True, checkpoint=_checkpoint(state), state=state, now=_NOW
    )


def test_any_changed_input_defeats_the_checkpoint() -> None:
    stored = _state()
    for changed in (
        _state(files=[["a.jsonl", 11, 1.5]]),        # file grew
        _state(files=[["a.jsonl", 10, 2.5]]),        # file rewritten
        _state(files=[["a.jsonl", 10, 1.5], ["b.jsonl", 1, 1.0]]),  # new file
        _state(files=[]),                            # file deleted
        _state(window_day="2026-08-08"),             # day rolled over
        _state(history_days=90),                     # settings changed
        _state(retain_all_history=True),
        _state(timezone="UTC"),
    ):
        assert not collector.should_skip_collection(
            force=False,
            has_snapshot=True,
            checkpoint=_checkpoint(stored),
            state=changed,
            now=_NOW,
        ), changed


def test_force_and_a_missing_snapshot_always_collect() -> None:
    state = _state()
    assert not collector.should_skip_collection(
        force=True, has_snapshot=True, checkpoint=_checkpoint(state), state=state, now=_NOW
    )
    # Nothing on disk to fall back on: the checkpoint is irrelevant.
    assert not collector.should_skip_collection(
        force=False, has_snapshot=False, checkpoint=_checkpoint(state), state=state, now=_NOW
    )
    assert not collector.should_skip_collection(
        force=False, has_snapshot=True, checkpoint=None, state=state, now=_NOW
    )


def test_a_checkpoint_expires_after_a_day() -> None:
    state = _state()
    ttl = collector.COLLECTION_CHECKPOINT_TTL_SECONDS
    assert collector.should_skip_collection(
        force=False, has_snapshot=True,
        checkpoint=_checkpoint(state, age_seconds=ttl - 60), state=state, now=_NOW,
    )
    assert not collector.should_skip_collection(
        force=False, has_snapshot=True,
        checkpoint=_checkpoint(state, age_seconds=ttl + 1), state=state, now=_NOW,
    )
    # A checkpoint stamped in the future (clock change) is still bounded.
    assert collector.checkpoint_is_fresh(_checkpoint(state, age_seconds=-5), _NOW)


def test_a_source_that_moved_mid_run_is_not_vouched_for() -> None:
    before = _state()
    assert collector.checkpoint_should_persist(before, _state())
    assert not collector.checkpoint_should_persist(
        before, _state(files=[["a.jsonl", 99, 1.5]])
    )


# -- state + checkpoint IO --------------------------------------------------


def test_collection_state_tracks_the_real_source_files(tmp: Path) -> None:
    codex = tmp / "codex.jsonl"
    claude = tmp / "claude.jsonl"
    pricing = tmp / "pricing.json"
    for f in (codex, claude, pricing):
        f.write_text("{}", encoding="utf-8")

    saved = (
        collector.codex_session_paths,
        collector.claude_code_session_paths,
        collector._cc_switch_db_path,
        collector.paths.PRICING_JSON,
        collector.agent_host.source_file_paths,
        collector.workbuddy.session_paths,
    )
    try:
        # Cursor / Grok Build session files are covered in test_agent_host.py;
        # keep this test off the developer's real ~/.grok.
        collector.agent_host.source_file_paths = lambda: []  # type: ignore[assignment]
        # Same for WorkBuddy and the developer's real ~/.workbuddy.
        collector.workbuddy.session_paths = lambda: []  # type: ignore[assignment]
        collector.codex_session_paths = lambda: [str(codex)]  # type: ignore[assignment]
        collector.claude_code_session_paths = lambda: [str(claude)]  # type: ignore[assignment]
        collector._cc_switch_db_path = lambda: None  # type: ignore[assignment]
        collector.paths.PRICING_JSON = pricing  # type: ignore[assignment]

        first = collector.collection_state({"history_days": 180})
        assert [row[0] for row in first["files"]] == sorted(
            [str(codex), str(claude), str(pricing)]
        )

        # An unmodified tree produces an identical state.
        assert collector.collection_state({"history_days": 180}) == first

        # Appending to a log changes it...
        with codex.open("a", encoding="utf-8") as f:
            f.write("more\n")
        assert collector.collection_state({"history_days": 180}) != first

        # ...and so does editing the user-editable pricing table, which feeds
        # every cost in the snapshot (LL-007: a live file that wins over code).
        second = collector.collection_state({"history_days": 180})
        time.sleep(0.01)
        pricing.write_text('{"revision": 2}', encoding="utf-8")
        assert collector.collection_state({"history_days": 180}) != second

        # A deleted file drops out rather than raising.
        claude.unlink()
        assert all("claude.jsonl" not in row[0] for row in
                   collector.collection_state({"history_days": 180})["files"])
    finally:
        (
            collector.codex_session_paths,
            collector.claude_code_session_paths,
            collector._cc_switch_db_path,
            collector.paths.PRICING_JSON,
            collector.agent_host.source_file_paths,
            collector.workbuddy.session_paths,
        ) = saved  # type: ignore[assignment]


def test_checkpoint_round_trips_through_json(tmp: Path) -> None:
    target = tmp / "cache" / "collection-checkpoint.json"
    saved = (collector.paths.COLLECTION_CHECKPOINT_JSON, collector.paths.ensure_dirs)
    try:
        collector.paths.COLLECTION_CHECKPOINT_JSON = target  # type: ignore[assignment]
        collector.paths.ensure_dirs = lambda: target.parent.mkdir(  # type: ignore[assignment]
            parents=True, exist_ok=True
        )
        assert collector.load_collection_checkpoint() is None  # nothing written yet

        state = _state()
        collector.save_collection_checkpoint(state, now=_NOW)
        loaded = collector.load_collection_checkpoint()
        assert loaded is not None
        assert loaded["verified_at"] == _NOW
        # The JSON round trip must not perturb equality -- mtimes are floats and
        # the file rows are lists, not tuples.
        assert loaded["state"] == state
        assert collector.should_skip_collection(
            force=False, has_snapshot=True, checkpoint=loaded, state=state, now=_NOW
        )

        # Garbage, and a state written by a future schema, are both ignored.
        for bad in ("not json", "{}", '{"verified_at": "x", "state": {}}',
                    json.dumps({"verified_at": _NOW, "state": {"schema_version": 999}})):
            target.write_text(bad, encoding="utf-8")
            assert collector.load_collection_checkpoint() is None, bad
    finally:
        collector.paths.COLLECTION_CHECKPOINT_JSON, collector.paths.ensure_dirs = saved  # type: ignore[assignment]


# -- cache validation cost --------------------------------------------------


def test_full_validation_is_what_reads_file_contents(tmp: Path) -> None:
    """size+mtime is the cheap check; the fingerprint is the one that costs IO."""
    log = tmp / "session.jsonl"
    log.write_text("original\n", encoding="utf-8")
    meta = collector._file_meta(str(log))
    assert meta is not None
    entry = {
        "tool": "Codex",
        "size": meta[0],
        "mtime": meta[1],
        "records": [],
        "fingerprint": collector._content_fingerprint(str(log), meta[0]),
    }
    reads: list[str] = []
    saved_fp = collector._content_fingerprint
    try:
        def counting(path, size):
            reads.append(path)
            return saved_fp(path, size)

        collector._content_fingerprint = counting  # type: ignore[assignment]

        assert collector._cache_entry_fresh(entry, str(log), "Codex", full_validation=True)
        assert reads == [str(log)]

        reads.clear()
        assert collector._cache_entry_fresh(entry, str(log), "Codex", full_validation=False)
        assert reads == []  # no file content was read at all
    finally:
        collector._content_fingerprint = saved_fp  # type: ignore[assignment]


def test_a_rewrite_keeping_size_and_mtime_needs_full_validation(tmp: Path) -> None:
    """The blind spot the 24h checkpoint TTL exists to bound."""
    log = tmp / "session.jsonl"
    # Write bytes, not text: Windows text mode turns \n into \r\n, which would
    # make the "same size" premise of this test quietly false.
    log.write_bytes(b"original!")
    meta = collector._file_meta(str(log))
    assert meta is not None
    entry = {
        "tool": "Codex",
        "size": meta[0],
        "mtime": meta[1],
        "records": [],
        "fingerprint": collector._content_fingerprint(str(log), meta[0]),
    }

    # Same byte count, different bytes, mtime restored: only the content
    # fingerprint can tell these apart.
    import os

    log.write_bytes(b"rewritten")
    os.utime(log, (meta[1], meta[1]))
    assert collector._file_meta(str(log)) == meta, (collector._file_meta(str(log)), meta)

    assert collector._cache_entry_fresh(entry, str(log), "Codex", full_validation=False)
    assert not collector._cache_entry_fresh(entry, str(log), "Codex", full_validation=True)


# -- run_collection end to end ----------------------------------------------


class _Harness:
    """Drives run_collection against stubbed collection + IO."""

    def __init__(self, tmp: Path, states) -> None:
        self.tmp = tmp
        self.states = list(states)
        self.collections = 0
        self.writes = 0
        self.validations: list[bool] = []
        self._saved: tuple = ()

    def _state(self, settings=None):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def _collect(self, settings=None, *, force_full_validation=True):
        self.collections += 1
        self.validations.append(force_full_validation)
        return {"generated_at": "2026-08-07T12:00:00+08:00", "daily": [], "totals": {}}

    def __enter__(self):
        self._saved = (
            collector.collection_state,
            collector.collect_all,
            collector.write_outputs,
            collector.load_snapshot_safe,
            collector.paths.COLLECTION_CHECKPOINT_JSON,
            collector.paths.DATA_JSON,
            collector.paths.ensure_dirs,
        )
        collector.collection_state = self._state  # type: ignore[assignment]
        collector.collect_all = self._collect  # type: ignore[assignment]

        def write(data, settings=None):
            self.writes += 1

        collector.write_outputs = write  # type: ignore[assignment]
        collector.load_snapshot_safe = lambda: {"persisted": True}  # type: ignore[assignment]
        collector.paths.COLLECTION_CHECKPOINT_JSON = self.tmp / "checkpoint.json"  # type: ignore[assignment]
        snapshot = self.tmp / "usage.json"
        snapshot.write_text("{}", encoding="utf-8")
        collector.paths.DATA_JSON = snapshot  # type: ignore[assignment]
        collector.paths.ensure_dirs = lambda: None  # type: ignore[assignment]
        return self

    def __exit__(self, *exc) -> None:
        (
            collector.collection_state,
            collector.collect_all,
            collector.write_outputs,
            collector.load_snapshot_safe,
            collector.paths.COLLECTION_CHECKPOINT_JSON,
            collector.paths.DATA_JSON,
            collector.paths.ensure_dirs,
        ) = self._saved  # type: ignore[assignment]


def test_run_collection_skips_a_second_identical_refresh(tmp: Path) -> None:
    with _Harness(tmp, [_state()]) as h:
        _, first = collector.run_collection({"history_days": 180})
        assert first == collector.COLLECTION_UPDATED
        assert (h.collections, h.writes) == (1, 1)
        # No checkpoint existed, so the first run paid for full validation.
        assert h.validations == [True]

        data, second = collector.run_collection({"history_days": 180})
        assert second == collector.COLLECTION_UNCHANGED
        assert data == {"persisted": True}  # the snapshot on disk, untouched
        assert (h.collections, h.writes) == (1, 1), "the skip must do no work"

        # A forced refresh ignores the checkpoint and validates fully again.
        _, third = collector.run_collection({"history_days": 180}, force=True)
        assert third == collector.COLLECTION_UPDATED
        assert (h.collections, h.writes) == (2, 2)
        assert h.validations[-1] is True


def test_a_fresh_checkpoint_buys_the_cheap_validation(tmp: Path) -> None:
    """Once vouched for, a changed-input refresh can trust size+mtime."""
    changed = _state(files=[["a.jsonl", 10, 1.5]]), _state(files=[["a.jsonl", 20, 9.5]])
    with _Harness(tmp, [changed[0]]) as h:
        collector.run_collection({"history_days": 180})  # writes the checkpoint
        h.states = [changed[1]]  # a log grew since
        _, outcome = collector.run_collection({"history_days": 180})
        assert outcome == collector.COLLECTION_UPDATED
        assert h.validations == [True, False], h.validations


def test_a_log_appended_mid_run_blocks_the_checkpoint(tmp: Path) -> None:
    """The guard must fire, not merely stay quiet: a source that moved while we
    were reading it was captured in a state we cannot describe, so recording it
    would let the next refresh skip work it still owes."""
    before, after = _state(), _state(files=[["a.jsonl", 4096, 7.5]])
    with _Harness(tmp, [before, after]) as h:
        _, outcome = collector.run_collection({"history_days": 180})
        assert outcome == collector.COLLECTION_UPDATED_SOURCE_CHANGED
        assert h.writes == 1, "the snapshot is still persisted"
        assert not collector.paths.COLLECTION_CHECKPOINT_JSON.exists(), (
            "an unstable run must not be vouched for"
        )

    # Control: the same harness with a stable state DOES write the checkpoint,
    # so the assertion above is testing the guard and not a broken harness.
    with _Harness(tmp, [before]) as h:
        _, outcome = collector.run_collection({"history_days": 180})
        assert outcome == collector.COLLECTION_UPDATED
        assert collector.paths.COLLECTION_CHECKPOINT_JSON.exists()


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
