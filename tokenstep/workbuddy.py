# -*- coding: utf-8 -*-
"""WorkBuddy token consumption, read from its local session logs.

Unlike Cursor / Grok Build (see agent_host.py), WorkBuddy records REAL usage:
every model response is written to
``~/.workbuddy/projects/<project>/<session-id>.jsonl`` with the provider's own
usage block attached, so nothing here is estimated.

Shape of one usage-bearing line (WorkBuddy is CodeBuddy-based)::

    {"id": ..., "type": "function_call" | "message", "timestamp": <epoch ms>,
     "sessionId": ...,
     "providerData": {
        "model": "glm-5.3", "messageId": ..., "conversationRequestId": ...,
        "rawUsage": {"prompt_tokens": 35551, "completion_tokens": 281,
                     "total_tokens": 35832, "prompt_cache_hit_tokens": 13824,
                     "completion_tokens_details": {"reasoning_tokens": 194}, ...},
        "usage": {"inputTokens": ..., "outputTokens": ..., ...}}}

``prompt_tokens`` already includes the cached part and ``completion_tokens``
includes reasoning, i.e. the same convention as Codex, so the totals go through
the shared ``canonical_usage_counts``.

Only ONE line per model response carries usage (reasoning / tool-result lines
never do), and ``messageId`` identifies the response; it is the dedup key, also
across files, so a forked session that replays old lines cannot double count.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

TOOL_NAME = "WorkBuddy"
SOURCE_NAME = "workbuddy-jsonl"

_ROOT_ENV = "TOKENSTEP_WORKBUDDY_DIR"


def workbuddy_root() -> Path:
    override = os.environ.get(_ROOT_ENV)
    if override:
        return Path(override)
    return Path.home() / ".workbuddy"


def session_paths() -> list[str]:
    """Every session transcript, sorted for a stable checkpoint."""
    projects = workbuddy_root() / "projects"
    if not projects.is_dir():
        return []
    try:
        return sorted(str(p) for p in projects.rglob("*.jsonl") if p.is_file())
    except OSError:
        return []


def _num(value: Any) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return 0


def _first_positive(*values: Any) -> int:
    for value in values:
        number = _num(value)
        if number > 0:
            return number
    return 0


def _detail(container: Any, key: str) -> Any:
    """``container`` is a dict or a one-element list of dicts (inputTokensDetails)."""
    if isinstance(container, list):
        container = container[0] if container else None
    return container.get(key) if isinstance(container, dict) else None


def _canonical(
    prompt: int, completion: int, cached: int, written: int, reasoning: int, total: int
) -> dict[str, int] | None:
    from . import collector  # noqa: PLC0415 - collector imports this module

    # The usual shape: prompt_tokens includes the cache buckets. If the provider
    # instead reports them on top (cache larger than the prompt), fold them in.
    inclusive = (cached + written) <= prompt
    usage = collector.canonical_usage_counts(
        prompt,
        completion,
        written,
        cached,
        reasoning,
        input_includes_cached_tokens=inclusive,
        explicit_total_tokens=total,
        explicit_total_is_authoritative=inclusive,
    )
    return usage if usage["total_tokens"] > 0 else None


def usage_from_line(obj: dict[str, Any]) -> dict[str, int] | None:
    """Canonical usage for one log line, or None when it carries none."""
    pd = obj.get("providerData")
    pd = pd if isinstance(pd, dict) else {}

    raw = pd.get("rawUsage")
    if isinstance(raw, dict) and (raw.get("prompt_tokens") or raw.get("completion_tokens")):
        return _canonical(
            _num(raw.get("prompt_tokens")),
            _num(raw.get("completion_tokens")),
            _first_positive(
                raw.get("prompt_cache_hit_tokens"),
                _detail(raw.get("prompt_tokens_details"), "cached_tokens"),
                raw.get("cache_read_input_tokens"),
                raw.get("cached_tokens"),
            ),
            _first_positive(
                raw.get("cache_creation_input_tokens"), raw.get("prompt_cache_write_tokens")
            ),
            _first_positive(
                _detail(raw.get("completion_tokens_details"), "reasoning_tokens"),
                raw.get("completion_thinking_tokens"),
            ),
            _num(raw.get("total_tokens")),
        )

    camel = pd.get("usage")
    if isinstance(camel, dict) and (camel.get("inputTokens") or camel.get("outputTokens")):
        return _canonical(
            _num(camel.get("inputTokens")),
            _num(camel.get("outputTokens")),
            _num(_detail(camel.get("inputTokensDetails"), "cached_tokens")),
            0,
            _num(_detail(camel.get("outputTokensDetails"), "reasoning_tokens")),
            _num(camel.get("totalTokens")),
        )

    message = obj.get("message")
    snake = message.get("usage") if isinstance(message, dict) else None
    if isinstance(snake, dict) and (snake.get("input_tokens") or snake.get("output_tokens")):
        return _canonical(
            _num(snake.get("input_tokens")),
            _num(snake.get("output_tokens")),
            _num(snake.get("cache_read_input_tokens")),
            _num(snake.get("cache_creation_input_tokens")),
            0,
            _num(snake.get("total_tokens")),
        )
    return None


def scan_session_file(path: str) -> list[dict[str, Any]]:
    """Usage records of one transcript, one per model response."""
    from . import collector  # noqa: PLC0415

    responses: dict[str, dict[str, Any]] = {}
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for line_no, line in enumerate(handle, 1):
            # Cheap pre-filter: most lines are tool output / snapshots. Every
            # usage block key ("usage", "rawUsage", "Usage") contains "sage".
            if "sage" not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            usage = usage_from_line(obj)
            if usage is None:
                continue
            day = collector.date_from_epoch(obj.get("timestamp"))
            if not day:
                continue
            pd = obj.get("providerData")
            pd = pd if isinstance(pd, dict) else {}
            message_id = collector._nonempty(pd.get("messageId"))  # noqa: SLF001
            line_id = collector._nonempty(obj.get("id"))  # noqa: SLF001
            if message_id:
                key = f"message:{message_id}"
            elif line_id:
                key = f"line:{line_id}"
            else:
                key = f"pos:{path}:{line_no}"
            if key in responses:
                continue
            responses[key] = {
                "date": day,
                "timestamp": collector.iso_from_epoch(obj.get("timestamp")),
                "tool": TOOL_NAME,
                "model": collector.model_key(
                    collector._first_nonempty(  # noqa: SLF001
                        pd.get("model"), pd.get("requestModelId"), pd.get("requestModelName")
                    )
                ),
                "usage": usage,
                "source": SOURCE_NAME,
                "request_id": collector._nonempty(pd.get("conversationRequestId")),  # noqa: SLF001
                "response_id": message_id,
                "session_id": collector._first_nonempty(  # noqa: SLF001
                    obj.get("sessionId"), obj.get("session_id")
                ),
            }
    return list(responses.values())
