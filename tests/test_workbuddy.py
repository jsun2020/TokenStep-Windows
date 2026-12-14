# -*- coding: utf-8 -*-
"""WorkBuddy: real token usage read from ~/.workbuddy/projects/**/*.jsonl.

Run directly (``python tests/test_workbuddy.py``); every ``test_*`` function is
self-contained and uses a throw-away directory, never the real ~/.workbuddy.
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tokenstep import collector, settings as settings_mod, workbuddy  # noqa: E402

# 2026-12-14 12:00:00 +08:00 in epoch milliseconds.
TS_MS = 1_797_220_800_000
TS_DAY = "2026-12-14"


class _Env:
    """Point the module at a temp ~/.workbuddy."""

    def __init__(self, tmp: Path) -> None:
        self.root = tmp / ".workbuddy"
        (self.root / "projects").mkdir(parents=True)
        self._old = os.environ.get("TOKENSTEP_WORKBUDDY_DIR")
        os.environ["TOKENSTEP_WORKBUDDY_DIR"] = str(self.root)

    def close(self) -> None:
        if self._old is None:
            os.environ.pop("TOKENSTEP_WORKBUDDY_DIR", None)
        else:
            os.environ["TOKENSTEP_WORKBUDDY_DIR"] = self._old

    def write(self, project: str, name: str, lines: list) -> str:
        folder = self.root / "projects" / project
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.jsonl"
        text = "\n".join(l if isinstance(l, str) else json.dumps(l) for l in lines) + "\n"
        path.write_text(text, encoding="utf-8")
        return str(path)


def _raw(prompt=1000, completion=100, cached=400, reasoning=30, **extra) -> dict:
    raw = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_cache_hit_tokens": cached,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }
    raw.update(extra)
    return raw


def _line(message_id="m1", raw=None, kind="function_call", model="glm-5.3", ts=TS_MS, **pd) -> dict:
    provider = {"messageId": message_id, "conversationRequestId": "r1", "model": model}
    if raw is not None:
        provider["rawUsage"] = raw
    provider.update(pd)
    return {
        "id": f"id-{message_id}-{kind}",
        "type": kind,
        "timestamp": ts,
        "sessionId": "s1",
        "providerData": provider,
    }


def _scan(env: _Env, lines: list) -> list:
    return workbuddy.scan_session_file(env.write("p", "s1", lines))


def _with_env(fn):
    with tempfile.TemporaryDirectory() as d:
        env = _Env(Path(d))
        try:
            return fn(env)
        finally:
            env.close()


# -- usage normalisation -------------------------------------------------------


def test_raw_usage_is_inclusive_like_codex() -> None:
    def run(env):
        (rec,) = _scan(env, [_line(raw=_raw())])
        usage = rec["usage"]
        assert usage["input_tokens"] == 1000  # prompt_tokens already holds the cache
        assert usage["output_tokens"] == 100
        assert usage["cache_read_input_tokens"] == 400
        assert usage["reasoning_output_tokens"] == 30
        assert usage["total_tokens"] == 1100  # reasoning/cache are NOT added on top
        assert rec["tool"] == "WorkBuddy" and rec["source"] == workbuddy.SOURCE_NAME

    _with_env(run)


def test_cache_hit_falls_back_to_prompt_tokens_details() -> None:
    def run(env):
        raw = {
            "prompt_tokens": 500,
            "completion_tokens": 50,
            "total_tokens": 550,
            "prompt_tokens_details": {"cached_tokens": 120},
        }
        (rec,) = _scan(env, [_line(raw=raw)])
        assert rec["usage"]["cache_read_input_tokens"] == 120
        assert rec["usage"]["input_tokens"] == 500

    _with_env(run)


def test_cache_reported_on_top_of_the_prompt_is_folded_in() -> None:
    def run(env):
        raw = {"prompt_tokens": 100, "completion_tokens": 10, "cache_read_input_tokens": 500}
        (rec,) = _scan(env, [_line(raw=raw)])
        assert rec["usage"]["input_tokens"] == 600
        assert rec["usage"]["total_tokens"] == 610

    _with_env(run)


def test_camel_case_usage_is_used_when_there_is_no_raw_usage() -> None:
    def run(env):
        line = _line(usage={
            "inputTokens": 700,
            "outputTokens": 70,
            "totalTokens": 770,
            "inputTokensDetails": [{"cached_tokens": 300}],
            "outputTokensDetails": [{"reasoning_tokens": 20}],
        })
        (rec,) = _scan(env, [line])
        usage = rec["usage"]
        assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (700, 70, 770)
        assert usage["cache_read_input_tokens"] == 300 and usage["reasoning_output_tokens"] == 20

    _with_env(run)


def test_message_level_usage_is_the_last_fallback() -> None:
    def run(env):
        line = {
            "id": "x", "type": "message", "timestamp": TS_MS, "sessionId": "s1",
            "providerData": {"messageId": "m9", "model": "glm-5.4"},
            "message": {"usage": {"input_tokens": 300, "output_tokens": 30, "cache_read_input_tokens": 100}},
        }
        (rec,) = _scan(env, [line])
        assert rec["usage"]["total_tokens"] == 330 and rec["model"] == "glm-5.4"

    _with_env(run)


# -- what gets counted ---------------------------------------------------------


def test_lines_without_usage_and_broken_lines_are_ignored() -> None:
    def run(env):
        lines = [
            "not json at all",
            "",
            {"type": "reasoning", "timestamp": TS_MS, "providerData": {"messageId": "m1"}},
            {"type": "function_call_result", "timestamp": TS_MS, "output": "tokens: 5"},
            _line("m1", raw=_raw()),
            "{\"truncated\": ",  # a line the app was still writing
        ]
        recs = _scan(env, lines)
        assert len(recs) == 1

    _with_env(run)


def test_one_response_is_counted_once() -> None:
    def run(env):
        lines = [_line("m1", raw=_raw()), _line("m1", raw=_raw(), kind="message")]
        assert len(_scan(env, lines)) == 1

    _with_env(run)


def test_distinct_responses_add_up() -> None:
    def run(env):
        lines = [_line("m1", raw=_raw()), _line("m2", raw=_raw(prompt=200, completion=20, cached=0))]
        total = sum(r["usage"]["total_tokens"] for r in _scan(env, lines))
        assert total == 1100 + 220

    _with_env(run)


def test_day_comes_from_the_epoch_millisecond_timestamp() -> None:
    def run(env):
        (rec,) = _scan(env, [_line(raw=_raw())])
        assert rec["date"] == TS_DAY, rec["date"]
        assert rec["timestamp"].startswith(TS_DAY)

    _with_env(run)


def test_model_falls_back_and_defaults_to_unknown() -> None:
    def run(env):
        lines = [
            _line("a", raw=_raw(), model=None, requestModelId="step-5"),
            _line("b", raw=_raw(), model=None),
        ]
        models = sorted(r["model"] for r in _scan(env, lines))
        assert models == ["step-5", "unknown"], models

    _with_env(run)


# -- collector integration -----------------------------------------------------


def _fresh_cache() -> dict:
    return {"version": collector.CACHE_VERSION, "files": {}}


def test_collect_workbuddy_dedupes_across_files() -> None:
    def run(env):
        env.write("p1", "a", [_line("m1", raw=_raw()), _line("m2", raw=_raw())])
        env.write("p2", "b", [_line("m2", raw=_raw()), _line("m3", raw=_raw())])  # fork replays m2
        records, meta = collector.collect_workbuddy(_fresh_cache(), set())
        assert sorted(r["response_id"] for r in records) == ["m1", "m2", "m3"]
        assert meta["status"] == "ok" and meta["files"] == 2 and meta["records"] == 3

    _with_env(run)


def test_collect_workbuddy_reports_missing_when_nothing_is_there() -> None:
    def run(env):
        records, meta = collector.collect_workbuddy(_fresh_cache(), set())
        assert records == [] and meta["status"] == "missing"

    _with_env(run)


def test_collect_workbuddy_reuses_the_cache_for_unchanged_files() -> None:
    def run(env):
        env.write("p", "s1", [_line("m1", raw=_raw())])
        cache = _fresh_cache()
        first, _ = collector.collect_workbuddy(cache, set())
        original = workbuddy.scan_session_file

        def boom(path):  # a re-read here would be a cache miss
            raise AssertionError("unchanged file was parsed again")

        workbuddy.scan_session_file = boom
        try:
            second, _ = collector.collect_workbuddy(cache, set())
        finally:
            workbuddy.scan_session_file = original
        assert second == first

    _with_env(run)


def test_a_grown_file_is_rescanned() -> None:
    def run(env):
        path = env.write("p", "s1", [_line("m1", raw=_raw())])
        cache = _fresh_cache()
        collector.collect_workbuddy(cache, set())
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(_line("m2", raw=_raw())) + "\n")
        records, _ = collector.collect_workbuddy(cache, set())
        assert len(records) == 2

    _with_env(run)


def _collect_all(settings: dict) -> dict:
    """collect_all with every other source stubbed out (no real logs, no disk)."""
    names = (
        "collect_codex",
        "collect_claude_code",
        "collect_cc_switch_proxy",
        "load_cache_state",
        "save_cache",
        "load_snapshot_safe",
    )
    saved = [getattr(collector, n) for n in names]
    empty = {"status": "missing", "files": 0, "records": 0}
    collector.collect_codex = lambda cache, live, modified_since=None, **kw: ([], dict(empty))
    collector.collect_claude_code = lambda cache, live, modified_since=None, **kw: ([], dict(empty))
    collector.collect_cc_switch_proxy = lambda database=None: ([], dict(empty))
    collector.load_cache_state = lambda: (_fresh_cache(), None)
    collector.save_cache = lambda cache: None
    collector.load_snapshot_safe = lambda: {}
    try:
        return collector.collect_all(settings)
    finally:
        for name, fn in zip(names, saved):
            setattr(collector, name, fn)


_NO_AGENT_HOST = {"include_agent_host_estimates": False, "history_days": 3650, "retain_all_history": True}


def test_collect_all_reports_workbuddy_as_its_own_tool() -> None:
    def run(env):
        env.write("p", "s1", [_line("m1", raw=_raw()), _line("m2", raw=_raw(prompt=2000, completion=0, cached=0))])
        return _collect_all(dict(_NO_AGENT_HOST))

    result = _with_env(run)
    tools = {row["tool"]: row for row in result["tools"]}
    assert set(tools) == {"WorkBuddy"}, tools
    assert tools["WorkBuddy"]["tokens"] == 1100 + 2000
    day = next(r for r in result["daily"] if r["date"] == TS_DAY)
    assert day["tools"]["WorkBuddy"] == 3100 and day["total_tokens"] == 3100
    assert result["totals"]["tokens"] == 3100
    assert result["sources"]["WorkBuddy"]["status"] == "ok"
    assert not result["sources"]["WorkBuddy"].get("estimated")  # real numbers, not an estimate
    assert result["models"][0]["model"] == "glm-5.3"
    assert result["models"][0]["cost"] > 0  # priced through the shared pricing table (glm rate)


def test_collect_all_can_switch_workbuddy_off() -> None:
    def run(env):
        env.write("p", "s1", [_line("m1", raw=_raw())])
        return _collect_all({**_NO_AGENT_HOST, "include_workbuddy": False})

    result = _with_env(run)
    assert result["totals"]["tokens"] == 0 and result["tools"] == []
    assert result["sources"]["WorkBuddy"]["status"] == "disabled"


def test_checkpoint_state_follows_workbuddy_files_and_switch() -> None:
    def run(env):
        path = env.write("p", "s1", [_line("m1", raw=_raw())])
        on = collector.collection_state({"include_agent_host_estimates": False})
        off = collector.collection_state(
            {"include_agent_host_estimates": False, "include_workbuddy": False}
        )
        return path, on, off

    path, on, off = _with_env(run)
    assert path in [row[0] for row in on["files"]]
    assert path not in [row[0] for row in off["files"]]
    assert on["include_workbuddy"] is True and off["include_workbuddy"] is False
    assert on != off


def test_setting_defaults_on_and_round_trips() -> None:
    assert settings_mod.DEFAULTS["include_workbuddy"] is True
    assert settings_mod.normalize({})["include_workbuddy"] is True
    assert settings_mod.normalize({"include_workbuddy": False})["include_workbuddy"] is False


def _run() -> int:
    tests = [
        (n, f) for n, f in sorted(globals().items())
        if n.startswith("test_") and callable(f)
    ]
    failed = 0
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
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
