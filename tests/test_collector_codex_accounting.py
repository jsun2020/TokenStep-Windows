# -*- coding: utf-8 -*-
"""Tests for Codex cumulative-delta token accounting (macOS 0.1.45, revision 8).

Codex logs a running ``total_token_usage`` per session. Usage for one turn is
the difference between consecutive readings -- summing ``last_token_usage``
instead (what this port did before) drifts from the session's own totals.

No pytest dependency. Run with:
    python tests/test_collector_codex_accounting.py
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tokenstep import collector  # noqa: E402


# --------------------------------------------------------------------------- #
# Log builders
# --------------------------------------------------------------------------- #


def _usage(total: int, *, inp: int | None = None, out: int = 0, cached: int = 0,
           reasoning: int = 0) -> dict:
    """A Codex usage payload (input is inclusive of cached reads)."""
    if inp is None:
        inp = total - out
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
    }


def _session_meta(session_id: str, timestamp: str, parent: str | None = None) -> str:
    payload: dict = {"id": session_id}
    if parent:
        payload["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}
    return json.dumps({"type": "session_meta", "timestamp": timestamp, "payload": payload})


def _turn_context(model: str, timestamp: str) -> str:
    return json.dumps(
        {"type": "turn_context", "timestamp": timestamp, "payload": {"model": model}}
    )


def _token_count(timestamp: str, *, cumulative: dict | None = None,
                 last: dict | None = None, context_window: int = 0) -> str:
    info: dict = {}
    if cumulative is not None:
        info["total_token_usage"] = cumulative
    if last is not None:
        info["last_token_usage"] = last
    if context_window:
        info["model_context_window"] = context_window
    return json.dumps(
        {
            "type": "event_msg",
            "timestamp": timestamp,
            "payload": {"type": "token_count", "info": info},
        }
    )


def _write_session(tmp: Path, name: str, lines: list[str], day: str = "21") -> Path:
    root = tmp / ".codex" / "sessions" / "2026" / "06" / day
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _collect(tmp: Path, cache: dict | None = None) -> tuple[list[dict], dict]:
    original_home = collector.Path.home
    try:
        collector.Path.home = staticmethod(lambda: tmp)  # type: ignore[assignment]
        return collector.collect_codex(
            cache if cache is not None else {"version": collector.CACHE_VERSION, "files": {}},
            set(),
        )
    finally:
        collector.Path.home = original_home  # type: ignore[assignment]


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #


def test_cumulative_deltas_are_the_per_turn_usage(tmp: Path) -> None:
    collector.configure_timezone("Asia/Shanghai")
    _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(100, out=20),
                     last=_usage(100, out=20)),
        _token_count("2026-06-21T02:00:00Z", cumulative=_usage(250, out=50),
                     last=_usage(150, out=30)),
        _token_count("2026-06-21T03:00:00Z", cumulative=_usage(400, out=90),
                     last=_usage(150, out=40)),
    ])

    records, meta = _collect(tmp)
    assert meta["status"] == "ok", meta
    assert [r["usage"]["total_tokens"] for r in records] == [100, 150, 150], records
    # The session's own final cumulative reading is the ground truth.
    assert sum(r["usage"]["total_tokens"] for r in records) == 400
    assert meta["exact_records"] == 3, meta
    assert meta["accounting_revision"] == collector.CODEX_ACCOUNTING_REVISION
    assert meta["token_breakdown"]["processed_tokens"] == 400, meta["token_breakdown"]
    assert all(r["model"] == "gpt-5.4" for r in records), records


def test_repeated_cumulative_reading_is_not_counted_twice(tmp: Path) -> None:
    collector.configure_timezone("Asia/Shanghai")
    _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(100, out=20)),
        _token_count("2026-06-21T01:00:05Z", cumulative=_usage(100, out=20)),
        _token_count("2026-06-21T02:00:00Z", cumulative=_usage(180, out=40)),
    ])

    records, meta = _collect(tmp)
    assert [r["usage"]["total_tokens"] for r in records] == [100, 80], records
    assert meta["duplicate_records"] == 1, meta


def test_context_window_sentinel_is_skipped(tmp: Path) -> None:
    """A zeroed reading equal to the context window is metadata, not a reset."""
    collector.configure_timezone("Asia/Shanghai")
    window = 272_000
    _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(300_000, out=1_000)),
        _token_count(
            "2026-06-21T01:30:00Z",
            cumulative={
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "reasoning_output_tokens": 0,
                "total_tokens": window,
            },
            last=_usage(0, inp=0),
            context_window=window,
        ),
        _token_count("2026-06-21T02:00:00Z", cumulative=_usage(320_000, out=1_500)),
    ])

    records, meta = _collect(tmp)
    assert [r["usage"]["total_tokens"] for r in records] == [300_000, 20_000], records
    assert meta["counter_resets"] == 0, meta
    assert meta["skipped_records"] == 1, meta


def test_credible_counter_reset_starts_a_new_epoch(tmp: Path) -> None:
    """A genuine restart -- corroborated by the event's own last usage."""
    collector.configure_timezone("Asia/Shanghai")
    _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(400, out=100)),
        _token_count("2026-06-21T02:00:00Z", cumulative=_usage(120, out=20),
                     last=_usage(120, out=20)),
        _token_count("2026-06-21T03:00:00Z", cumulative=_usage(200, out=40)),
    ])

    records, meta = _collect(tmp)
    assert [r["usage"]["total_tokens"] for r in records] == [400, 120, 80], records
    assert meta["counter_resets"] == 1, meta


def test_uncorroborated_counter_drop_is_skipped(tmp: Path) -> None:
    """A lone lower reading that nothing confirms must not invent usage."""
    collector.configure_timezone("Asia/Shanghai")
    _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(400, out=100)),
        _token_count("2026-06-21T02:00:00Z", cumulative=_usage(120, out=20)),
    ])

    records, meta = _collect(tmp)
    assert [r["usage"]["total_tokens"] for r in records] == [400], records
    assert meta["counter_resets"] == 0, meta
    assert meta["skipped_records"] == 1, meta


def test_forked_session_does_not_recount_inherited_tokens(tmp: Path) -> None:
    """A subagent thread starts from its parent's running total."""
    collector.configure_timezone("Asia/Shanghai")
    _write_session(tmp, "a-parent.jsonl", [
        _session_meta("parent-1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(100, out=20)),
        _token_count("2026-06-21T02:00:00Z", cumulative=_usage(300, out=60)),
    ])
    _write_session(tmp, "b-child.jsonl", [
        _session_meta("child-1", "2026-06-21T02:30:00Z", parent="parent-1"),
        _turn_context("gpt-5.4", "2026-06-21T02:30:00Z"),
        # The fork inherits the parent's cumulative counter.
        _token_count("2026-06-21T02:30:00Z", cumulative=_usage(300, out=60)),
        _token_count("2026-06-21T03:00:00Z", cumulative=_usage(500, out=110)),
    ])

    records, meta = _collect(tmp)
    totals = sorted(r["usage"]["total_tokens"] for r in records)
    # parent: 100 + 200, child: only its own 200 (not the inherited 300).
    assert totals == [100, 200, 200], records
    assert sum(totals) == 500
    assert meta["inherited_records"] == 1, meta
    assert meta["inherited_tokens"] == 300, meta


def test_unrelated_session_reusing_totals_is_not_treated_as_a_fork(tmp: Path) -> None:
    """Without a parent link, identical totals are two separate sessions."""
    collector.configure_timezone("Asia/Shanghai")
    _write_session(tmp, "a.jsonl", [
        _session_meta("s-a", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(300, out=60)),
    ])
    _write_session(tmp, "b.jsonl", [
        _session_meta("s-b", "2026-06-21T02:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T02:00:00Z"),
        _token_count("2026-06-21T02:00:00Z", cumulative=_usage(300, out=60)),
    ])

    records, meta = _collect(tmp)
    assert sum(r["usage"]["total_tokens"] for r in records) == 600, records
    assert meta["inherited_records"] == 0, meta


def test_legacy_session_without_cumulative_falls_back_to_last_usage(tmp: Path) -> None:
    collector.configure_timezone("Asia/Shanghai")
    _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", last=_usage(100, out=20)),
        _token_count("2026-06-21T02:00:00Z", last=_usage(150, out=30)),
    ])

    records, meta = _collect(tmp)
    assert [r["usage"]["total_tokens"] for r in records] == [100, 150], records
    assert meta["legacy_records"] == 2, meta
    assert meta["exact_records"] == 0, meta
    assert records[0]["data_source"] == "codex_last_usage_legacy_estimate"


def test_inconsistent_breakdown_keeps_the_total_and_is_flagged(tmp: Path) -> None:
    """When the buckets cannot add up, keep the delta total and say so."""
    collector.configure_timezone("Asia/Shanghai")
    _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(100, inp=80, out=20)),
        # Output went DOWN while the total climbed: the split is unusable.
        _token_count("2026-06-21T02:00:00Z", cumulative=_usage(250, inp=240, out=10)),
    ])

    records, meta = _collect(tmp)
    assert [r["usage"]["total_tokens"] for r in records] == [100, 150], records
    second = records[1]["usage"]
    assert second["input_tokens"] == 0 and second["output_tokens"] == 0, second
    assert meta["unknown_breakdown_records"] == 1, meta
    assert records[1]["data_source"] == "codex_total_usage_delta_unknown_breakdown"


def test_scan_cache_is_reused_and_invalidated_by_content(tmp: Path) -> None:
    collector.configure_timezone("Asia/Shanghai")
    path = _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(100, out=20)),
    ])
    cache = {"version": collector.CACHE_VERSION, "files": {}}
    records, _ = _collect(tmp, cache)
    assert len(records) == 1
    assert cache["files"][str(path)]["codex_scan"]["canonical_session_id"] == "s1"

    # Prove the second pass reads the CACHE and not the file: plant a scan that
    # could not have come from the file on disk.
    planted = json.loads(json.dumps(cache["files"][str(path)]["codex_scan"]))
    planted["events"][0]["cumulative"]["total_tokens"] = 777
    planted["events"][0]["cumulative"]["input_tokens"] = 757
    cache["files"][str(path)]["codex_scan"] = planted
    records, _ = _collect(tmp, cache)
    assert [r["usage"]["total_tokens"] for r in records] == [777], records

    # Appending to the session invalidates the entry (size and mtime moved).
    path.write_text(
        path.read_text(encoding="utf-8")
        + _token_count("2026-06-21T02:00:00Z", cumulative=_usage(300, out=60))
        + "\n",
        encoding="utf-8",
    )
    assert collector.cached_codex_scan(cache, str(path)) is None
    records, _ = _collect(tmp, cache)
    assert [r["usage"]["total_tokens"] for r in records] == [100, 200], records

    # Same size and mtime but different bytes must also invalidate: size+mtime
    # alone cannot see an in-place rewrite, the content fingerprint can.
    stamped = cache["files"][str(path)]
    path.write_text(
        path.read_text(encoding="utf-8").replace("300", "301"), encoding="utf-8"
    )
    os.utime(path, (stamped["mtime"], stamped["mtime"]))
    meta = collector._file_meta(str(path))
    assert meta is not None and meta[0] == stamped["size"], (meta, stamped["size"])
    assert collector.cached_codex_scan(cache, str(path)) is None


def test_session_appended_to_during_the_scan_is_not_cached(tmp: Path) -> None:
    """A file still being written must be re-read next refresh, not frozen."""
    collector.configure_timezone("Asia/Shanghai")
    path = _write_session(tmp, "session.jsonl", [
        _session_meta("s1", "2026-06-21T01:00:00Z"),
        _turn_context("gpt-5.4", "2026-06-21T01:00:00Z"),
        _token_count("2026-06-21T01:00:00Z", cumulative=_usage(100, out=20)),
    ])
    cache = {"version": collector.CACHE_VERSION, "files": {}}
    scan = collector.scan_codex_session_file(str(path))
    stale_meta = collector._file_meta(str(path))
    assert scan is not None and stale_meta is not None

    time.sleep(0.01)
    path.write_text(path.read_text(encoding="utf-8") + _token_count(
        "2026-06-21T02:00:00Z", cumulative=_usage(300, out=60)) + "\n", encoding="utf-8")

    collector.store_codex_scan(cache, str(path), scan, stale_meta)
    assert cache["files"] == {}, cache


def test_stale_cache_revision_is_reported(tmp: Path) -> None:
    """An older cache is discarded, and the run knows it is a recalibration."""
    cache_path = tmp / "collector-cache.json"
    original = collector.paths.COLLECTOR_CACHE_JSON
    try:
        collector.paths.COLLECTOR_CACHE_JSON = cache_path  # type: ignore[assignment]
        cache_path.write_text(
            json.dumps({"version": 4, "files": {"a": {"tool": "Codex"}}}), encoding="utf-8"
        )
        cache, stale = collector.load_cache_state()
        assert cache == {"version": collector.CACHE_VERSION, "files": {}}, cache
        assert stale == 4

        cache_path.write_text(
            json.dumps({"version": collector.CACHE_VERSION, "files": {}}), encoding="utf-8"
        )
        _, stale = collector.load_cache_state()
        assert stale is None
    finally:
        collector.paths.COLLECTOR_CACHE_JSON = original  # type: ignore[assignment]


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
