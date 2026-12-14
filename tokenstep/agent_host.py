# -*- coding: utf-8 -*-
"""Cursor / Grok Build token consumption, ESTIMATED from local agent sessions.

Why an estimate: neither app writes per-request usage to disk. Cursor's own
``tokenCount`` fields are all zero and its dashboard API needs a DPoP-bound
token we cannot replay; Grok Build keeps only conversation blobs plus a few
context-window snapshots. What *is* on disk, for both, is the full conversation
in ``~/.grok/agent-host-daemon/sessions/<id>/session.sqlite`` -- the Cursor
agent harness and Grok Build share one host daemon.

How the numbers are built (kept deliberately boring):

* ``manifest.origin`` tells the apps apart: ``migrated-from-renderer-*`` is a
  Cursor IDE session, everything else (``host-native``) is Grok Build.
* Each assistant message is one model call. Call *k* of *N* is assumed to have
  re-sent the fixed prompt (system + tools + skills, measured from the
  context-window snapshots in the same file) plus the first k/N of the
  conversation, capped at the context window.
* Text is counted with a light heuristic (4 ASCII chars or 1 non-ASCII char per
  token). Content that only the server saw (hidden reasoning) is not counted.
* A session has no per-message clock, so its total is spread evenly over the
  user prompts that carry a ``<timestamp>`` tag (falling back to the session's
  creation time).

Records are flagged ``estimated`` and carry ``source = "agent-host-estimate"``.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from . import paths

TOOL_CURSOR = "Cursor"
TOOL_GROK = "Grok Build"
SOURCE_NAME = "agent-host-estimate"

# Bump when the estimation method changes so cached per-session records are
# recomputed instead of silently mixing two methods.
ESTIMATOR_REVISION = 1

# Fixed prompt size (system prompt + tool definitions + rules + skills + MCP +
# subagents) when a session has no context snapshot. Measured on a real Grok
# Build session: ~29k.
DEFAULT_BASE_TOKENS = 29_000
# Hard ceiling of the harness context window (snapshots report max = 300000).
CONTEXT_WINDOW_TOKENS = 300_000
# One stored message is never sent whole beyond this; stops a single giant tool
# dump from dominating a session.
MAX_MESSAGE_TOKENS = 50_000
# Flat cost of an attached image.
IMAGE_TOKENS = 1_500

# Provider blobs duplicate the visible content; the rest are structural labels.
_SKIP_KEYS = frozenset(
    {"signature", "providerOptions", "anthropicNativeContent", "type", "id", "toolCallId"}
)
_CONVERSATION_CATEGORIES = frozenset({"conversation", "summarized_conversation"})
_TS_TAG = re.compile(r"<timestamp>\s*([^<]{6,80}?)\s*</timestamp>")
_TS_ZONE = re.compile(r"^(?P<text>.*?)\s*\(UTC(?P<sign>[+-])(?P<h>\d{1,2})(?::?(?P<m>\d{2}))?\)\s*$")
_TS_FORMAT = "%A, %b %d, %Y, %I:%M %p"


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def agent_host_root() -> Path:
    override = os.environ.get("TOKENSTEP_AGENT_HOST_DIR")
    if override:
        return Path(override)
    return Path.home() / ".grok" / "agent-host-daemon"


def session_db_paths() -> list[str]:
    sessions = agent_host_root() / "sessions"
    try:
        return sorted(str(p) for p in sessions.glob("*/session.sqlite") if p.is_file())
    except OSError:
        return []


def source_file_paths() -> list[str]:
    """Every file whose change can alter the estimate (db + WAL per session)."""
    out: list[str] = []
    for db in session_db_paths():
        out.append(db)
        wal = db + "-wal"
        if os.path.exists(wal):
            out.append(wal)
    return out


def _signature(db_path: str) -> list[float] | None:
    sig: list[float] = []
    for suffix in ("", "-wal"):
        try:
            st = os.stat(db_path + suffix)
            sig.extend((float(st.st_size), float(st.st_mtime)))
        except OSError:
            if suffix == "":
                return None
            sig.extend((0.0, 0.0))
    return sig


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    non_ascii = len(text) - len(text.encode("ascii", "ignore"))
    ascii_chars = len(text) - non_ascii
    return int(math.ceil(ascii_chars / 4.0 + non_ascii))


def _walk_tokens(obj: Any) -> int:
    if isinstance(obj, str):
        return estimate_tokens(obj)
    if isinstance(obj, list):
        return sum(_walk_tokens(item) for item in obj)
    if isinstance(obj, dict):
        kind = obj.get("type")
        if kind in ("image", "image_url", "file"):
            return IMAGE_TOKENS
        return sum(_walk_tokens(v) for k, v in obj.items() if k not in _SKIP_KEYS)
    return 0


def message_tokens(message: dict[str, Any]) -> int:
    return min(MAX_MESSAGE_TOKENS, _walk_tokens(message.get("content")))


def _strings(obj: Any, limit: int = 6):
    """First few text strings of a message (enough to find a timestamp tag)."""
    stack = [obj]
    seen = 0
    while stack and seen < limit:
        cur = stack.pop(0)
        if isinstance(cur, str):
            seen += 1
            yield cur
        elif isinstance(cur, list):
            stack[0:0] = cur
        elif isinstance(cur, dict):
            stack[0:0] = [v for k, v in cur.items() if k not in _SKIP_KEYS]


def parse_user_timestamp(message: dict[str, Any]) -> dt.datetime | None:
    """Timezone-aware time from a ``<timestamp>`` tag in a user message."""
    for text in _strings(message.get("content")):
        match = _TS_TAG.search(text[:2000])
        if not match:
            continue
        zone = _TS_ZONE.match(match.group(1))
        if not zone:
            continue
        try:
            naive = dt.datetime.strptime(zone.group("text"), _TS_FORMAT)
        except ValueError:
            continue
        offset = dt.timedelta(hours=int(zone.group("h")), minutes=int(zone.group("m") or 0))
        if zone.group("sign") == "-":
            offset = -offset
        return naive.replace(tzinfo=dt.timezone(offset))
    return None


def _model_name(message: dict[str, Any]) -> str | None:
    def pick(options: Any) -> str | None:
        if isinstance(options, dict):
            cursor = options.get("cursor")
            if isinstance(cursor, dict):
                name = cursor.get("modelName")
                if isinstance(name, str) and name.strip():
                    return name.strip()
        return None

    found = pick(message.get("providerOptions"))
    if found:
        return found
    content = message.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                found = pick(part.get("providerOptions"))
                if found:
                    return found
    return None


# ---------------------------------------------------------------------------
# Context-window snapshots (protobuf) -> fixed prompt size
# ---------------------------------------------------------------------------


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _fields(buf: bytes) -> list[tuple[int, Any]]:
    i = 0
    out: list[tuple[int, Any]] = []
    while i < len(buf):
        tag, i = _varint(buf, i)
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            length, i = _varint(buf, i)
            if i + length > len(buf):
                raise ValueError("truncated")
            value = buf[i : i + length]
            i += length
        elif wire == 1:
            value = buf[i : i + 8]
            i += 8
        elif wire == 5:
            value = buf[i : i + 4]
            i += 4
        else:
            raise ValueError("bad wire type")
        out.append((field, value))
    return out


def _collect_categories(buf: bytes, out: dict[str, int], depth: int = 0) -> None:
    try:
        fields = _fields(buf)
    except (ValueError, IndexError):
        return
    by_field = {f: v for f, v in fields}
    ident, tokens = by_field.get(1), by_field.get(3)
    if isinstance(ident, bytes) and isinstance(tokens, int) and re.fullmatch(rb"[a-z_]{2,40}", ident):
        out[ident.decode("ascii")] = tokens
        return
    if depth >= 4:
        return
    for _, value in fields:
        if isinstance(value, bytes) and len(value) > 2:
            _collect_categories(value, out, depth + 1)


def snapshot_base_tokens(blob: bytes) -> int | None:
    """Fixed-prompt tokens from one context-window snapshot blob, if it is one.

    Layout: 4-byte little-endian length, JSON header, then a protobuf whose
    nested messages list ``{id, label, tokens}`` categories.
    """
    if len(blob) < 8 or blob[4:5] != b"{":
        return None
    length = int.from_bytes(blob[:4], "little")
    if length <= 0 or 4 + length >= len(blob):
        return None
    categories: dict[str, int] = {}
    _collect_categories(blob[4 + length :], categories)
    if "system_prompt" not in categories:
        return None
    return sum(v for k, v in categories.items() if k not in _CONVERSATION_CATEGORIES)


# ---------------------------------------------------------------------------
# Reading one session
# ---------------------------------------------------------------------------


def _connect(db_path: str) -> tuple[sqlite3.Connection, str | None]:
    """Open read-only, falling back through WAL-hostile modes.

    Returns (connection, temp_dir_to_remove). The host daemon may be stopped,
    leaving a WAL that a plain read-only open cannot recover; in that case copy
    the db + WAL aside and let SQLite replay it there.
    """
    uri = Path(db_path).as_posix()
    last: Exception | None = None
    try:
        conn = sqlite3.connect(f"file:{uri}?mode=ro", uri=True, timeout=5)
        conn.execute("select count(*) from sqlite_master").fetchone()
        return conn, None
    except sqlite3.Error as exc:
        last = exc
    tmp = tempfile.mkdtemp(prefix="tokenstep-agent-")
    try:
        for suffix in ("", "-wal", "-shm"):
            src = db_path + suffix
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(tmp, "session.sqlite" + suffix))
        conn = sqlite3.connect(os.path.join(tmp, "session.sqlite"), timeout=5)
        conn.execute("select count(*) from sqlite_master").fetchone()
        return conn, tmp
    except sqlite3.Error as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise last or exc


def read_session(db_path: str) -> dict[str, Any] | None:
    """Digest one session db into the few numbers the estimator needs."""
    conn, tmp = _connect(db_path)
    try:
        manifest: dict[str, Any] = {}
        row = conn.execute(
            "select value from ItemTable where key='agentHost:sessionManifest'"
        ).fetchone()
        if row and row[0]:
            try:
                manifest = json.loads(row[0])
            except (ValueError, TypeError):
                manifest = {}

        users: list[tuple[dt.datetime | None, int]] = []
        assistants: list[tuple[str | None, int]] = []
        tool_tokens = 0
        base_tokens: int | None = None

        cursor = conn.execute("select value from cursorDiskKV where key like 'agentKv:blob:%'")
        for (value,) in cursor:
            if not isinstance(value, (bytes, bytearray)) or not value:
                continue
            value = bytes(value)
            if value[:1] != b"{":
                snap = snapshot_base_tokens(value) if len(value) < 20_000 else None
                if snap is not None:
                    base_tokens = max(base_tokens or 0, snap)
                continue
            try:
                message = json.loads(value)
            except ValueError:
                continue
            if not isinstance(message, dict) or "role" not in message or "content" not in message:
                continue
            role = message["role"]
            if role == "user":
                users.append((parse_user_timestamp(message), message_tokens(message)))
            elif role == "assistant":
                assistants.append((_model_name(message), message_tokens(message)))
            elif role == "tool":
                tool_tokens += message_tokens(message)
    finally:
        conn.close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)

    if not assistants:
        return None
    return {
        "manifest": manifest,
        "users": users,
        "assistants": assistants,
        "tool_tokens": tool_tokens,
        "base_tokens": base_tokens,
    }


def tool_for_origin(origin: str | None) -> str:
    text = (origin or "").lower()
    if "cursor" in text or "renderer" in text:
        return TOOL_CURSOR
    return TOOL_GROK


# ---------------------------------------------------------------------------
# Estimation
# ---------------------------------------------------------------------------


def estimate_session_usage(
    *,
    base_tokens: int,
    user_tokens: int,
    tool_tokens: int,
    assistant_tokens: int,
    calls: int,
) -> dict[str, int]:
    """Total usage of one session given its call count and content sizes."""
    base = max(0, min(base_tokens, CONTEXT_WINDOW_TOKENS))
    fresh_content = user_tokens + tool_tokens
    total_input = 0.0
    for k in range(1, calls + 1):
        # Call k has seen the first k/N of the user+tool content and the k-1
        # replies before it -- never its own reply.
        context = base + fresh_content * k / calls + assistant_tokens * (k - 1) / calls
        total_input += min(context, CONTEXT_WINDOW_TOKENS)
    total_input_i = int(round(total_input))
    fresh = min(total_input_i, base + fresh_content)
    cache_read = max(0, total_input_i - fresh)
    return {
        "input_tokens": total_input_i,
        "output_tokens": assistant_tokens,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": cache_read,
        "reasoning_output_tokens": 0,
        "total_tokens": total_input_i + assistant_tokens,
    }


def _split(value: int, parts: int) -> list[int]:
    base, extra = divmod(value, parts)
    shares = [base] * parts
    shares[-1] += extra
    return shares


def _scale(usage: dict[str, int], numerator: int, denominator: int) -> dict[str, int]:
    scaled = {k: int(round(v * numerator / denominator)) for k, v in usage.items()}
    scaled["total_tokens"] = scaled["input_tokens"] + scaled["output_tokens"]
    return scaled


def build_records(session: dict[str, Any], tz: dt.tzinfo, session_id: str = "") -> list[dict[str, Any]]:
    manifest = session["manifest"]
    tool = tool_for_origin(manifest.get("origin"))
    assistants: list[tuple[str | None, int]] = session["assistants"]
    users: list[tuple[dt.datetime | None, int]] = session["users"]
    calls = len(assistants)

    usage = estimate_session_usage(
        base_tokens=session["base_tokens"] if session["base_tokens"] else DEFAULT_BASE_TOKENS,
        user_tokens=sum(t for _, t in users),
        tool_tokens=session["tool_tokens"],
        assistant_tokens=sum(t for _, t in assistants),
        calls=calls,
    )
    if usage["total_tokens"] <= 0:
        return []

    # Per-model share of the session, by number of model calls.
    counts: dict[str, int] = {}
    for model, _ in assistants:
        counts[model or "unknown"] = counts.get(model or "unknown", 0) + 1
    if "unknown" in counts and len(counts) > 1:
        # Unattributed calls follow the dominant named model.
        dominant = max((m for m in counts if m != "unknown"), key=lambda m: counts[m])
        counts[dominant] += counts.pop("unknown")

    anchors = sorted(ts for ts, _ in users if ts is not None)
    if not anchors:
        created = manifest.get("createdAtMs")
        try:
            anchors = [dt.datetime.fromtimestamp(float(created) / 1000.0, dt.timezone.utc)]
        except (TypeError, ValueError, OSError, OverflowError):
            return []

    records: list[dict[str, Any]] = []
    for model, count in sorted(counts.items()):
        model_usage = _scale(usage, count, calls)
        shares = {key: _split(value, len(anchors)) for key, value in model_usage.items()}
        for index, anchor in enumerate(anchors):
            part = {key: shares[key][index] for key in model_usage}
            part["total_tokens"] = part["input_tokens"] + part["output_tokens"]
            if part["total_tokens"] <= 0:
                continue
            local = anchor.astimezone(tz)
            records.append(
                {
                    "date": local.date().isoformat(),
                    "timestamp": local.isoformat(),
                    "tool": tool,
                    "model": model,
                    "usage": part,
                    "source": SOURCE_NAME,
                    "session_id": session_id,
                    "request_id": None,
                    "response_id": None,
                    "estimated": True,
                }
            )
    return records


# ---------------------------------------------------------------------------
# Collection with a per-session cache
# ---------------------------------------------------------------------------


def _load_cache() -> dict[str, Any]:
    empty = {"revision": ESTIMATOR_REVISION, "sessions": {}}
    try:
        with paths.AGENT_HOST_CACHE_JSON.open("r", encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        return empty
    if (
        not isinstance(cache, dict)
        or cache.get("revision") != ESTIMATOR_REVISION
        or not isinstance(cache.get("sessions"), dict)
    ):
        return empty
    return cache


def _save_cache(cache: dict[str, Any]) -> None:
    try:
        paths.ensure_dirs()
        tmp = paths.AGENT_HOST_CACHE_JSON.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(paths.AGENT_HOST_CACHE_JSON)
    except Exception:
        pass


def collect(
    tz: dt.tzinfo, modified_since: float | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Estimated Cursor + Grok Build records, plus a source-status dict."""
    db_paths = session_db_paths()
    cache = _load_cache()
    old_sessions: dict[str, Any] = cache["sessions"]
    new_sessions: dict[str, Any] = {}
    records: list[dict[str, Any]] = []
    failures = 0
    scanned = 0

    for db_path in db_paths:
        sig = _signature(db_path)
        if sig is None:
            continue
        # sig = [db_size, db_mtime, wal_size, wal_mtime]; newest of the two.
        if modified_since is not None and max(sig[1], sig[3]) < modified_since:
            continue
        scanned += 1
        entry = old_sessions.get(db_path)
        if isinstance(entry, dict) and entry.get("sig") == sig and isinstance(entry.get("records"), list):
            new_sessions[db_path] = entry
            records.extend(entry["records"])
            continue
        try:
            session = read_session(db_path)
        except Exception:
            failures += 1
            if isinstance(entry, dict) and isinstance(entry.get("records"), list):
                # Keep the last good estimate rather than dropping the session.
                new_sessions[db_path] = entry
                records.extend(entry["records"])
            continue
        session_id = Path(db_path).parent.name
        built = build_records(session, tz, session_id) if session else []
        new_sessions[db_path] = {"sig": sig, "records": built}
        records.extend(built)

    _save_cache({"revision": ESTIMATOR_REVISION, "sessions": new_sessions})

    by_tool: dict[str, int] = {}
    for record in records:
        by_tool[record["tool"]] = by_tool.get(record["tool"], 0) + record["usage"]["total_tokens"]
    meta: dict[str, Any] = {
        "status": "ok" if records else ("missing" if not db_paths else "empty"),
        "files": scanned,
        "records": len(records),
        "estimated": True,
        "failed_sessions": failures,
        "tokens_by_tool": by_tool,
    }
    return records, meta
