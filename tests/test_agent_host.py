# -*- coding: utf-8 -*-
"""Tests for the Cursor / Grok Build estimated token source (agent_host.py).

Neither app records real per-request usage, so TokenStep estimates it from the
conversation stored in the shared agent-host session databases. These tests pin
the contract: which app a session belongs to, how days are assigned, that the
estimate is deterministic and bounded, and that a broken session never erases
the last good number.

No pytest dependency. Run with:
    python tests/test_agent_host.py
"""
from __future__ import annotations

import datetime as dt
import inspect
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tokenstep import agent_host, paths  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=8))


# -- fixture builders --------------------------------------------------------


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb_field(number: int, value) -> bytes:
    if isinstance(value, int):
        return _pb_varint(number << 3) + _pb_varint(value)
    if isinstance(value, str):
        value = value.encode()
    return _pb_varint(number << 3 | 2) + _pb_varint(len(value)) + value


def _snapshot_blob(categories: dict[str, int], used: int = 100_000) -> bytes:
    header = json.dumps({"version": 1, "turns": [0, 0]}).encode()
    cats = b"".join(
        _pb_field(3, _pb_field(1, name) + _pb_field(2, name.title()) + _pb_field(3, tokens))
        for name, tokens in categories.items()
    )
    nested = _pb_field(1, used) + _pb_field(2, 300_000) + cats
    body = _pb_field(5, _pb_field(1, used) + _pb_field(2, 300_000) + _pb_field(3, nested))
    return len(header).to_bytes(4, "little") + header + body


def _user(text: str, stamp: str | None = None) -> bytes:
    if stamp:
        text = f"<timestamp>{stamp}</timestamp>\n<user_query>{text}</user_query>"
    return json.dumps(
        {"role": "user", "content": [{"type": "text", "text": text}]}
    ).encode()


def _assistant(text: str, model: str = "claude-sonnet-5-5-high") -> bytes:
    return json.dumps(
        {
            "id": "1",
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": text,
                    "providerOptions": {"cursor": {"modelName": model}},
                }
            ],
            "providerOptions": {"cursor": {"anthropicNativeContent": "x" * 4000}},
        }
    ).encode()


def _tool(text: str) -> bytes:
    return json.dumps(
        {"id": "t", "role": "tool", "content": [{"type": "tool-result", "output": text}]}
    ).encode()


def _make_session(
    root: Path,
    sid: str,
    origin: str,
    blobs: list[bytes],
    created_ms: int = 1_797_000_000_000,
) -> str:
    folder = root / "sessions" / sid
    folder.mkdir(parents=True)
    db = folder / "session.sqlite"
    con = sqlite3.connect(db)
    con.execute("create table ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    con.execute("create table cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    manifest = {"sessionId": sid, "origin": origin, "createdAtMs": created_ms}
    con.execute(
        "insert into ItemTable values (?, ?)",
        ("agentHost:sessionManifest", json.dumps(manifest)),
    )
    for index, blob in enumerate(blobs):
        con.execute("insert into cursorDiskKV values (?, ?)", (f"agentKv:blob:{index:064d}", blob))
    con.commit()
    con.close()
    return str(db)


class _Env:
    """Point the module at a temp agent-host dir and a temp cache file."""

    def __init__(self, tmp: Path) -> None:
        self.root = tmp / "agent-host-daemon"
        self.root.mkdir()
        self._old_env = os.environ.get("TOKENSTEP_AGENT_HOST_DIR")
        self._old_cache = paths.AGENT_HOST_CACHE_JSON
        self._old_dirs = paths.ensure_dirs
        os.environ["TOKENSTEP_AGENT_HOST_DIR"] = str(self.root)
        paths.AGENT_HOST_CACHE_JSON = tmp / "agent-host-cache.json"
        paths.ensure_dirs = lambda: None

    def close(self) -> None:
        if self._old_env is None:
            os.environ.pop("TOKENSTEP_AGENT_HOST_DIR", None)
        else:
            os.environ["TOKENSTEP_AGENT_HOST_DIR"] = self._old_env
        paths.AGENT_HOST_CACHE_JSON = self._old_cache
        paths.ensure_dirs = self._old_dirs


# -- estimation primitives ---------------------------------------------------


def test_estimate_tokens_ascii_and_cjk() -> None:
    assert agent_host.estimate_tokens("") == 0
    assert agent_host.estimate_tokens("abcd" * 10) == 10  # 4 ASCII chars / token
    assert agent_host.estimate_tokens("你好世界") == 4  # 1 token per CJK char


def test_message_tokens_ignores_signatures_and_provider_blobs() -> None:
    message = json.loads(_assistant("a" * 400))
    # 400 ASCII chars -> 100 tokens; the 4000-char provider blob must not count.
    assert agent_host.message_tokens(message) == 100


def test_message_tokens_is_capped() -> None:
    message = json.loads(_tool("x" * 4_000_000))
    assert agent_host.message_tokens(message) == agent_host.MAX_MESSAGE_TOKENS


def test_images_are_a_flat_cost() -> None:
    message = {"role": "user", "content": [{"type": "image", "image": "A" * 500_000}]}
    assert agent_host.message_tokens(message) == agent_host.IMAGE_TOKENS


def test_parse_user_timestamp_offsets() -> None:
    parsed = agent_host.parse_user_timestamp(
        json.loads(_user("hi", "Monday, Dec 14, 2026, 2:42 PM (UTC+8)"))
    )
    assert parsed == dt.datetime(2026, 12, 14, 14, 42, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    west = agent_host.parse_user_timestamp(
        json.loads(_user("hi", "Friday, Nov 27, 2026, 1:54 AM (UTC-5)"))
    )
    assert west.utcoffset() == dt.timedelta(hours=-5)
    half = agent_host.parse_user_timestamp(
        json.loads(_user("hi", "Friday, Nov 27, 2026, 1:54 PM (UTC+5:30)"))
    )
    assert half.utcoffset() == dt.timedelta(hours=5, minutes=30)


def test_parse_user_timestamp_rejects_garbage() -> None:
    assert agent_host.parse_user_timestamp(json.loads(_user("no tag at all"))) is None
    assert (
        agent_host.parse_user_timestamp(json.loads(_user("x", "someday soon (UTC+8)"))) is None
    )


def test_origin_decides_the_app() -> None:
    assert agent_host.tool_for_origin("migrated-from-renderer-cas") == agent_host.TOOL_CURSOR
    assert agent_host.tool_for_origin("host-native") == agent_host.TOOL_GROK
    assert agent_host.tool_for_origin(None) == agent_host.TOOL_GROK


def test_snapshot_base_tokens_sums_only_the_fixed_prompt() -> None:
    blob = _snapshot_blob(
        {
            "system_prompt": 1_800,
            "tools": 7_900,
            "skills": 10_300,
            "conversation": 80_000,
            "summarized_conversation": 5_000,
        }
    )
    assert agent_host.snapshot_base_tokens(blob) == 1_800 + 7_900 + 10_300


def test_snapshot_base_tokens_ignores_other_blobs() -> None:
    assert agent_host.snapshot_base_tokens(b"") is None
    assert agent_host.snapshot_base_tokens(b"\x89PNG\r\n\x1a\n" + b"0" * 64) is None
    assert agent_host.snapshot_base_tokens((5).to_bytes(4, "little") + b"{}" + b"abc") is None


def test_single_call_resends_prompt_once() -> None:
    usage = agent_host.estimate_session_usage(
        base_tokens=30_000, user_tokens=100, tool_tokens=0, assistant_tokens=50, calls=1
    )
    assert usage["input_tokens"] == 30_100  # base + user; a call never sees its own reply
    assert usage["output_tokens"] == 50
    assert usage["total_tokens"] == 30_150
    assert usage["cache_read_input_tokens"] == 0  # all of it is fresh on call 1


def test_context_grows_per_call_and_is_cached() -> None:
    usage = agent_host.estimate_session_usage(
        base_tokens=1_000, user_tokens=0, tool_tokens=3_000, assistant_tokens=1_000, calls=4
    )
    # call k sees 1000 + 3000*k/4 + 1000*(k-1)/4 = 1750, 2750, 3750, 4750.
    assert usage["input_tokens"] == 13_000
    assert usage["total_tokens"] == 13_000 + 1_000
    assert usage["cache_read_input_tokens"] == 13_000 - (1_000 + 3_000)


def test_context_is_capped_at_the_window() -> None:
    usage = agent_host.estimate_session_usage(
        base_tokens=30_000, user_tokens=0, tool_tokens=900_000, assistant_tokens=0, calls=10
    )
    assert usage["input_tokens"] <= 10 * agent_host.CONTEXT_WINDOW_TOKENS


# -- reading + records -------------------------------------------------------


def test_session_becomes_dated_records_for_the_right_app() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            blobs = [
                _snapshot_blob({"system_prompt": 2_000, "tools": 8_000, "conversation": 1}),
                _user("first", "Monday, Dec 14, 2026, 9:30 AM (UTC+8)"),
                _assistant("a" * 400),
                _tool("t" * 800),
                _user("second", "Tuesday, Dec 15, 2026, 11:00 PM (UTC+8)"),
                _assistant("b" * 400),
            ]
            _make_session(env.root, "s-cursor", "migrated-from-renderer-cas", blobs)
            _make_session(env.root, "s-grok", "host-native", blobs)
            records, meta = agent_host.collect(TZ)
        finally:
            env.close()

    assert meta["status"] == "ok" and meta["estimated"] is True
    assert {r["tool"] for r in records} == {"Cursor", "Grok Build"}
    cursor = [r for r in records if r["tool"] == "Cursor"]
    assert sorted({r["date"] for r in cursor}) == ["2026-12-14", "2026-12-15"]
    assert all(r["estimated"] and r["source"] == "agent-host-estimate" for r in records)
    assert all(r["usage"]["total_tokens"] > 0 for r in records)
    # Both days get an equal share of the session total.
    by_day = {
        day: sum(r["usage"]["total_tokens"] for r in cursor if r["date"] == day)
        for day in ("2026-12-14", "2026-12-15")
    }
    assert abs(by_day["2026-12-14"] - by_day["2026-12-15"]) <= 1


def test_measured_snapshot_base_beats_the_default() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            plain = [_user("q", "Monday, Dec 14, 2026, 9:30 AM (UTC+8)"), _assistant("a" * 40)]
            _make_session(env.root, "with", "host-native", [_snapshot_blob({"system_prompt": 1_000, "tools": 1_000, "conversation": 1})] + plain)
            _make_session(env.root, "without", "host-native", plain)
            records, _ = agent_host.collect(TZ)
        finally:
            env.close()
    totals = {r["session_id"]: r["usage"]["total_tokens"] for r in records}
    assert totals["with"] < agent_host.DEFAULT_BASE_TOKENS  # 2k base, not the 29k default
    assert totals["without"] > agent_host.DEFAULT_BASE_TOKENS


def test_mixed_models_split_the_session_by_call_count() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            blobs = [
                _user("q", "Monday, Dec 14, 2026, 9:30 AM (UTC+8)"),
                _assistant("a" * 400, "claude-opus-5-5-medium"),
                _assistant("a" * 401, "claude-sonnet-5-5-high"),
                _assistant("a" * 402, "claude-sonnet-5-5-high"),
                _assistant("a" * 403, "claude-sonnet-5-5-high"),
            ]
            _make_session(env.root, "mixed", "host-native", blobs)
            records, _ = agent_host.collect(TZ)
        finally:
            env.close()
    per_model = {}
    for r in records:
        per_model[r["model"]] = per_model.get(r["model"], 0) + r["usage"]["total_tokens"]
    assert set(per_model) == {"claude-opus-5-5-medium", "claude-sonnet-5-5-high"}
    ratio = per_model["claude-sonnet-5-5-high"] / per_model["claude-opus-5-5-medium"]
    assert 2.9 < ratio < 3.1  # 3 calls vs 1 call


def test_session_without_timestamps_falls_back_to_creation_time() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            created = int(dt.datetime(2026, 12, 10, 23, 30, tzinfo=dt.timezone.utc).timestamp() * 1000)
            blobs = [_user("no tag"), _assistant("a" * 40)]
            _make_session(env.root, "old", "host-native", blobs, created_ms=created)
            records, _ = agent_host.collect(TZ)
        finally:
            env.close()
    # 23:30 UTC is already the next day in UTC+8.
    assert [r["date"] for r in records] == ["2026-12-11"]


def test_session_with_no_model_calls_is_ignored() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            _make_session(env.root, "empty", "host-native", [_user("hello?")])
            records, meta = agent_host.collect(TZ)
        finally:
            env.close()
    assert records == []
    assert meta["status"] == "empty"


def test_missing_agent_host_reports_missing() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            records, meta = agent_host.collect(TZ)
        finally:
            env.close()
    assert records == [] and meta["status"] == "missing"


# -- cache behaviour ---------------------------------------------------------


def _one_session(env: _Env) -> str:
    return _make_session(
        env.root,
        "cached",
        "host-native",
        [_user("q", "Monday, Dec 14, 2026, 9:30 AM (UTC+8)"), _assistant("a" * 400)],
    )


def test_unchanged_session_is_not_re_read() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        original = agent_host.read_session
        try:
            _one_session(env)
            first, _ = agent_host.collect(TZ)

            def boom(_path):
                raise AssertionError("session was re-read although nothing changed")

            agent_host.read_session = boom
            second, _ = agent_host.collect(TZ)
        finally:
            agent_host.read_session = original
            env.close()
    assert first == second and first


def test_changed_session_is_re_read() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            db = _one_session(env)
            first, _ = agent_host.collect(TZ)
            con = sqlite3.connect(db)
            con.execute(
                "insert into cursorDiskKV values (?, ?)",
                ("agentKv:blob:" + "f" * 64, _assistant("z" * 4000)),
            )
            con.commit()
            con.close()
            second, _ = agent_host.collect(TZ)
        finally:
            env.close()
    assert sum(r["usage"]["total_tokens"] for r in second) > sum(
        r["usage"]["total_tokens"] for r in first
    )


def test_unreadable_session_keeps_its_last_good_estimate() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        original = agent_host.read_session
        try:
            db = _one_session(env)
            first, _ = agent_host.collect(TZ)
            with open(db, "ab") as f:  # change the signature so the cache is stale
                f.write(b"\0" * 16)

            def boom(_path):
                raise sqlite3.DatabaseError("database disk image is malformed")

            agent_host.read_session = boom
            second, meta = agent_host.collect(TZ)
        finally:
            agent_host.read_session = original
            env.close()
    assert second == first
    assert meta["failed_sessions"] == 1


def test_old_sessions_outside_the_window_are_skipped() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            _one_session(env)
            records, meta = agent_host.collect(TZ, modified_since=4_000_000_000.0)
        finally:
            env.close()
    assert records == [] and meta["files"] == 0


def test_estimator_revision_invalidates_the_cache() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        original = agent_host.ESTIMATOR_REVISION
        try:
            _one_session(env)
            agent_host.collect(TZ)
            cache = json.loads(paths.AGENT_HOST_CACHE_JSON.read_text(encoding="utf-8"))
            assert cache["revision"] == original
            agent_host.ESTIMATOR_REVISION = original + 1
            assert agent_host._load_cache()["sessions"] == {}
        finally:
            agent_host.ESTIMATOR_REVISION = original
            env.close()


# -- collector integration ---------------------------------------------------


def _collect_all(settings: dict) -> dict:
    """collect_all with every other source stubbed out (no real logs, no disk)."""
    from tokenstep import collector  # noqa: PLC0415

    names = (
        "collect_codex",
        "collect_claude_code",
        "collect_cc_switch_proxy",
        "collect_workbuddy",
        "load_cache_state",
        "save_cache",
        "load_snapshot_safe",
    )
    saved = [getattr(collector, n) for n in names]
    collector.collect_codex = lambda cache, live, modified_since=None, **kw: (
        [], {"status": "missing", "files": 0, "records": 0}
    )
    collector.collect_claude_code = lambda cache, live, modified_since=None, **kw: (
        [], {"status": "missing", "files": 0, "records": 0}
    )
    collector.collect_workbuddy = lambda cache, live, modified_since=None, **kw: (
        [], {"status": "missing", "files": 0, "records": 0}
    )
    collector.collect_cc_switch_proxy = lambda database=None: (
        [], {"status": "missing_db", "files": 0, "records": 0}
    )
    collector.load_cache_state = lambda: ({"version": collector.CACHE_VERSION, "files": {}}, None)
    collector.save_cache = lambda cache: None
    collector.load_snapshot_safe = lambda: {}
    try:
        return collector.collect_all(settings)
    finally:
        for name, fn in zip(names, saved):
            setattr(collector, name, fn)


def _two_app_sessions(env: _Env) -> None:
    blobs = [
        _user("q", "Monday, Dec 14, 2026, 9:30 AM (UTC+8)"),
        _assistant("a" * 400),
        _tool("t" * 400),
    ]
    _make_session(env.root, "c1", "migrated-from-renderer-cas", blobs)
    _make_session(env.root, "g1", "host-native", blobs)


def test_collect_all_reports_cursor_and_grok_build() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            _two_app_sessions(env)
            result = _collect_all({"history_days": 3650, "retain_all_history": True})
        finally:
            env.close()
    tools = {row["tool"]: row for row in result["tools"]}
    assert set(tools) == {"Cursor", "Grok Build"}
    assert tools["Cursor"]["tokens"] > 0 and tools["Grok Build"]["tokens"] > 0
    day = next(r for r in result["daily"] if r["date"] == "2026-12-14")
    assert day["tools"]["Cursor"] > 0 and day["tools"]["Grok Build"] > 0
    assert day["total_tokens"] == day["tools"]["Cursor"] + day["tools"]["Grok Build"]
    assert result["totals"]["tokens"] == day["total_tokens"]
    assert result["sources"]["Cursor / Grok Build (estimated)"]["estimated"] is True


def test_collect_all_can_switch_the_estimates_off() -> None:
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            _two_app_sessions(env)
            result = _collect_all(
                {
                    "history_days": 3650,
                    "retain_all_history": True,
                    "include_agent_host_estimates": False,
                }
            )
        finally:
            env.close()
    assert result["tools"] == []
    assert result["sources"]["Cursor / Grok Build (estimated)"]["status"] == "disabled"


def test_agent_host_files_invalidate_the_collection_checkpoint() -> None:
    from tokenstep import collector  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            db = _make_session(env.root, "g1", "host-native", [_assistant("a")])
            watched = [row[0] for row in collector.collection_state({})["files"]]
            muted = [
                row[0]
                for row in collector.collection_state({"include_agent_host_estimates": False})["files"]
            ]
        finally:
            env.close()
    assert db in watched and db not in muted


def test_setting_defaults_on_and_round_trips() -> None:
    from tokenstep import settings as settings_mod  # noqa: PLC0415

    assert settings_mod.DEFAULTS["include_agent_host_estimates"] is True
    assert settings_mod.normalize({})["include_agent_host_estimates"] is True
    assert settings_mod.normalize({"include_agent_host_estimates": False})[
        "include_agent_host_estimates"
    ] is False


def test_every_agent_has_a_chart_color() -> None:
    from tokenstep import collector  # noqa: PLC0415

    assert agent_host.TOOL_CURSOR in collector.TOOL_COLORS
    assert agent_host.TOOL_GROK in collector.TOOL_COLORS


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
