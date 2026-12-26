# -*- coding: utf-8 -*-
"""Token usage collector.

Ported from the macOS TokenStep Python collector. The reading logic is already
cross-platform (Path.home(), glob, sqlite); this module adapts the inputs/outputs
to the Windows %APPDATA% layout and exposes helper functions for the tray app.

Privacy: only usage metadata (date, model, client name, token counts) is stored.
Code, prompts, and conversation content are never stored or uploaded. The one
exception to "never read" is the ESTIMATED Cursor / Grok Build source
(agent_host.py): those apps record no usage, so it measures the length of the
locally stored conversation and keeps only the resulting counts.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import math
import os
import sqlite3
import traceback
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import agent_host, devices, paths, workbuddy

# Codex token accounting revision (macOS 0.1.45). Bumped whenever the way Codex
# usage is derived changes in a way that makes previously stored totals stale.
# rev 8 = cumulative ``total_token_usage`` deltas (replacing per-event
# ``last_token_usage`` summing), with fork-anchor inheritance, counter-reset
# handling and context-window sentinel skipping.
CODEX_ACCOUNTING_REVISION = 8

# The revision assumed for a snapshot written before the field existed (matches
# macOS DataService.legacyCodexAccountingRevision).
LEGACY_CODEX_ACCOUNTING_REVISION = 5

# Bump when the cached record shape changes, to invalidate old caches. macOS ties
# the cache version to the accounting revision (CollectorCache.currentVersion =
# codexAccountingRevision), so a revision bump forces a one-time re-parse.
CACHE_VERSION = CODEX_ACCOUNTING_REVISION

# Green "step" identity, matching the macOS SwiftUI app
# (tokenGreen / tokenGreenDark, GitHub-contribution greens).
TOOL_COLORS = {
    "Codex": "#2DA44E",
    "Claude Code": "#216E39",
    # CC Switch proxy sources (macOS 0.1.20+). Distinct green/teal shades so they
    # show up in the per-tool daily breakdown; unknown app types fall back to the
    # default color and still count toward totals.
    "Claude Code via CC Switch": "#1A7F4B",
    "Codex via CC Switch": "#3FB950",
    "Gemini via CC Switch": "#2C8C7C",
    # Estimated from local agent-host sessions (see agent_host.py).
    agent_host.TOOL_CURSOR: "#1F6FEB",
    agent_host.TOOL_GROK: "#8250DF",
    # Real usage read from WorkBuddy's own session logs (see workbuddy.py).
    workbuddy.TOOL_NAME: "#E36209",
}

# Bumped when the shipped default rates change. The live
# %APPDATA%\TokenStep\config\pricing.json is user-editable and wins over these
# defaults, so a rate fix here is inert until the live file is migrated
# (see migrate_pricing_table).
PRICING_REVISION = 2

# Rates that revision 1 shipped. Only entries still matching these are refreshed
# on migration, so a user's own edits are never overwritten.
_LEGACY_PRICING_RATES: dict[str, dict[str, float]] = {
    "claude-opus": {
        "input_usd_per_1m": 15.0,
        "output_usd_per_1m": 75.0,
        "cache_creation_usd_per_1m": 18.75,
        "cache_read_usd_per_1m": 1.5,
    },
}

DEFAULT_PRICING: dict[str, Any] = {
    "notes": "Rough local estimates only. Edit these numbers for bill-like cost tracking.",
    "revision": PRICING_REVISION,
    "default_total_usd_per_1m": 1.0,
    "tools": {
        "Codex": {"total_usd_per_1m": 1.0},
        "Claude Code": {"total_usd_per_1m": 3.0},
    },
    "models": {
        "gpt-5.5": {
            "openai_input_usd_per_1m": 5.0,
            "openai_cached_input_usd_per_1m": 0.5,
            "openai_output_usd_per_1m": 30.0,
        },
        "gpt-5.4": {
            "openai_input_usd_per_1m": 2.5,
            "openai_cached_input_usd_per_1m": 0.25,
            "openai_output_usd_per_1m": 15.0,
        },
        "gpt-5": {"total_usd_per_1m": 1.0},
        "gpt-5-codex": {"total_usd_per_1m": 1.0},
        # macOS 0.1.43 corrected the Opus estimate (was 15 / 75 / 18.75 / 1.5).
        "claude-opus": {
            "input_usd_per_1m": 5.0,
            "output_usd_per_1m": 25.0,
            "cache_creation_usd_per_1m": 6.25,
            "cache_read_usd_per_1m": 0.5,
        },
        "claude-sonnet": {
            "input_usd_per_1m": 3.0,
            "output_usd_per_1m": 15.0,
            "cache_creation_usd_per_1m": 3.75,
            "cache_read_usd_per_1m": 0.3,
        },
        "glm": {"total_usd_per_1m": 0.2},
        "minimax": {"total_usd_per_1m": 0.2},
    },
}

# Timezone resolved at collect time from settings (with a safe fallback).
_TZ_NAME = "Asia/Shanghai"
_LOCAL_TZ: dt.tzinfo = dt.timezone(dt.timedelta(hours=8))


def configure_timezone(name: str | None) -> None:
    """Set the local timezone used for day-bucketing.

    Windows has no IANA tz database, so ZoneInfo may be unavailable. Fall back to
    a fixed UTC+8 offset (Asia/Shanghai) when the named zone cannot be resolved.
    """
    global _TZ_NAME, _LOCAL_TZ
    name = name or "Asia/Shanghai"
    _TZ_NAME = name
    try:
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        _LOCAL_TZ = ZoneInfo(name)
    except Exception:
        _LOCAL_TZ = dt.timezone(dt.timedelta(hours=8))


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def parse_iso(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    try:
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(ts)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(_LOCAL_TZ)
    except Exception:
        return None


def date_from_iso(ts: str | None) -> str | None:
    parsed = parse_iso(ts)
    return parsed.date().isoformat() if parsed else None


def _epoch_seconds(value: int | float | str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    # Some sources store epoch milliseconds; scale down (matches macOS
    # epochSeconds — anything past year ~2286 in seconds is really ms).
    if seconds > 10_000_000_000:
        seconds /= 1_000.0
    return seconds


def date_from_epoch(seconds: int | float | str | None) -> str | None:
    value = _epoch_seconds(seconds)
    if value is None:
        return None
    try:
        return dt.datetime.fromtimestamp(value, _LOCAL_TZ).date().isoformat()
    except Exception:
        return None


def iso_from_epoch(seconds: int | float | str | None) -> str | None:
    """ISO-8601 timestamp from an epoch (s or ms). Used so CC Switch proxy rows
    carry a timestamp for cross-source dedup (matches macOS isoString(fromEpoch:))."""
    value = _epoch_seconds(seconds)
    if value is None:
        return None
    try:
        return dt.datetime.fromtimestamp(value, _LOCAL_TZ).isoformat()
    except Exception:
        return None


def _nonempty(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def _first_nonempty(*values: Any) -> str | None:
    for value in values:
        result = _nonempty(value)
        if result:
            return result
    return None


def empty_usage() -> dict[str, int]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "reasoning_output_tokens": 0,
        "total_tokens": 0,
    }


def _int_value(value: Any) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _first_present(raw: dict[str, Any], keys: tuple[str, ...]) -> int:
    """First key that exists in ``raw``, as a non-negative int (macOS ``value``)."""
    for key in keys:
        if key in raw:
            return max(0, _int_value(raw[key]))
    return 0


def canonical_usage_counts(
    raw_input_tokens: int,
    output_tokens: int,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    reasoning_output_tokens: int = 0,
    *,
    input_includes_cached_tokens: bool,
    explicit_total_tokens: int | None = None,
    explicit_total_is_authoritative: bool = False,
) -> dict[str, int]:
    """One canonical shape for every source (macOS 0.1.45 canonicalUsageCounts).

    ``input_tokens`` always ends up INCLUSIVE of the cache buckets, so the total
    is simply input + output. Sources that report input exclusive of cache (the
    Anthropic schema) get the cache buckets folded in; sources that already
    include them (Codex) are left alone. Reasoning tokens are a subset of output
    and are therefore never added on top -- the pre-0.1.45 total summed every
    bucket, which double-counted cached input and reasoning.
    """
    raw_input = max(0, raw_input_tokens)
    output = max(0, output_tokens)
    cache_creation = max(0, cache_creation_input_tokens)
    cache_read = max(0, cache_read_input_tokens)
    reasoning = max(0, reasoning_output_tokens)
    input_tokens = raw_input + (
        0 if input_includes_cached_tokens else cache_creation + cache_read
    )
    derived_total = input_tokens + output
    explicit_total = max(0, explicit_total_tokens or 0)
    if explicit_total_is_authoritative and explicit_total > 0:
        total = explicit_total
    else:
        total = derived_total if derived_total > 0 else explicit_total
    return {
        "input_tokens": input_tokens,
        "output_tokens": output,
        "cache_creation_input_tokens": cache_creation,
        "cache_read_input_tokens": cache_read,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
    }


def normalize_usage(raw: dict[str, Any] | None) -> dict[str, int]:
    """Anthropic-style usage (input excludes the cache buckets)."""
    if not isinstance(raw, dict):
        return empty_usage()
    explicit_total = None
    for key in ("total_tokens", "total"):
        if key in raw:
            explicit_total = max(0, _int_value(raw[key]))
            break
    return canonical_usage_counts(
        _first_present(raw, ("input_tokens", "input")),
        _first_present(raw, ("output_tokens", "output")),
        _first_present(raw, ("cache_creation_input_tokens",)),
        _first_present(raw, ("cache_read_input_tokens", "cached_input_tokens", "cached")),
        _first_present(raw, ("reasoning_output_tokens", "reasoning_tokens", "thoughts")),
        input_includes_cached_tokens=False,
        explicit_total_tokens=explicit_total,
    )


def normalize_codex_usage(raw: dict[str, Any] | None) -> dict[str, int]:
    """Codex usage: input already includes cached reads and the total is authoritative."""
    if not isinstance(raw, dict):
        return empty_usage()
    explicit_total = None
    for key in ("total_tokens", "total"):
        if key in raw:
            explicit_total = max(0, _int_value(raw[key]))
            break
    return canonical_usage_counts(
        _first_present(raw, ("input_tokens", "input")),
        _first_present(raw, ("output_tokens", "output")),
        _first_present(raw, ("cache_creation_input_tokens", "cache_write_input_tokens")),
        _first_present(raw, ("cached_input_tokens", "cache_read_input_tokens", "cached")),
        _first_present(raw, ("reasoning_output_tokens", "reasoning_tokens", "thoughts")),
        input_includes_cached_tokens=True,
        explicit_total_tokens=explicit_total,
        explicit_total_is_authoritative=True,
    )


def add_usage(a: dict[str, int], b: dict[str, int]) -> dict[str, int]:
    for key, value in b.items():
        a[key] = a.get(key, 0) + int(value or 0)
    return a


def model_key(model: str | None) -> str:
    value = (model or "unknown").strip()
    return value if value else "unknown"


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------


def load_pricing() -> dict[str, Any]:
    if paths.PRICING_JSON.exists():
        try:
            with paths.PRICING_JSON.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return DEFAULT_PRICING


def migrate_pricing_table(pricing: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Refresh shipped rates the user never touched. Returns (table, changed).

    The live pricing file is authoritative at runtime, so correcting a default
    rate in code does nothing for existing installs. Bring stale entries forward
    on a revision bump, but only where the stored rates still match exactly what
    the previous revision shipped -- anything the user edited is left alone.
    """
    if not isinstance(pricing, dict):
        # Unreadable shape: fall back to a fresh copy of the shipped defaults.
        return json.loads(json.dumps(DEFAULT_PRICING)), True
    try:
        revision = int(pricing.get("revision", 1) or 1)
    except (TypeError, ValueError):
        revision = 1
    if revision >= PRICING_REVISION:
        return pricing, False

    migrated = json.loads(json.dumps(pricing))
    models = migrated.get("models")
    if not isinstance(models, dict):
        models = {}
        migrated["models"] = models
    for name, legacy_rates in _LEGACY_PRICING_RATES.items():
        current = models.get(name)
        default_rates = DEFAULT_PRICING["models"].get(name)
        if default_rates is None:
            continue
        if current is None or current == legacy_rates:
            models[name] = dict(default_rates)
    migrated["revision"] = PRICING_REVISION
    return migrated, True


def ensure_pricing_file() -> None:
    """Write the default pricing table on first run, and migrate stale rates."""
    paths.ensure_dirs()
    if not paths.PRICING_JSON.exists():
        try:
            paths.PRICING_JSON.write_text(
                json.dumps(DEFAULT_PRICING, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        return

    try:
        with paths.PRICING_JSON.open("r", encoding="utf-8") as f:
            current = json.load(f)
    except Exception:
        return
    migrated, changed = migrate_pricing_table(current)
    if not changed:
        return
    try:
        paths.PRICING_JSON.write_text(
            json.dumps(migrated, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def match_pricing_model(pricing: dict[str, Any], model: str) -> dict[str, Any] | None:
    models = pricing.get("models", {})
    lower = model.lower()
    if model in models:
        return models[model]
    for key, value in models.items():
        if lower.startswith(key.lower()) or key.lower() in lower:
            return value
    return None


def estimate_cost(usage: dict[str, int], tool: str, model: str, pricing: dict[str, Any]) -> float:
    rates = match_pricing_model(pricing, model)
    if not rates:
        rates = pricing.get("tools", {}).get(tool)
    if not rates:
        rates = {"total_usd_per_1m": pricing.get("default_total_usd_per_1m", 0)}

    # Since macOS 0.1.45 input_tokens is INCLUSIVE of both cache buckets (see
    # canonical_usage_counts), so every per-part formula bills the uncached
    # remainder at the input rate and the cache buckets at their own rates.
    # Reasoning tokens are a subset of output and are never billed separately.
    cached = max(0, usage.get("cache_read_input_tokens", 0))
    cache_creation = max(0, usage.get("cache_creation_input_tokens", 0))
    uncached_input = max(0, usage.get("input_tokens", 0) - cached - cache_creation)
    output = max(0, usage.get("output_tokens", 0))

    # OpenAI-style per-part pricing (mirrors macOS openAICostByParts, used for
    # Codex GPT-5.x): cache writes are billed as ordinary input.
    if "openai_input_usd_per_1m" in rates:
        input_rate = float(rates.get("openai_input_usd_per_1m", 0))
        if not (uncached_input or cached or cache_creation or output):
            # Delta records whose bucket split was unusable carry a total only.
            return usage.get("total_tokens", 0) / 1_000_000 * input_rate
        return (
            (uncached_input + cache_creation) / 1_000_000 * input_rate
            + cached / 1_000_000 * float(rates.get("openai_cached_input_usd_per_1m", 0))
            + output / 1_000_000 * float(rates.get("openai_output_usd_per_1m", 0))
        )

    if "total_usd_per_1m" in rates:
        return usage.get("total_tokens", 0) / 1_000_000 * float(rates.get("total_usd_per_1m", 0))

    total = 0.0
    total += uncached_input / 1_000_000 * float(rates.get("input_usd_per_1m", 0))
    total += output / 1_000_000 * float(rates.get("output_usd_per_1m", 0))
    total += cache_creation / 1_000_000 * float(
        rates.get("cache_creation_usd_per_1m", rates.get("input_usd_per_1m", 0))
    )
    total += cached / 1_000_000 * float(rates.get("cache_read_usd_per_1m", 0))
    return total


# ---------------------------------------------------------------------------
# Incremental file cache
#
# Parsing every JSONL log on each refresh is wasteful (hundreds of MB). We cache
# the parsed records per file, keyed by path + size + mtime, and only re-parse a
# file when it changes. Mirrors the macOS collector's collector-cache.json.
# ---------------------------------------------------------------------------


def _file_meta(path: str) -> tuple[int, float] | None:
    try:
        st = os.stat(path)
        return int(st.st_size), float(st.st_mtime)
    except OSError:
        return None


def source_file_cutoff(history_days: int) -> float | None:
    """Epoch seconds before which log files are too old to scan.

    Mirrors macOS sourceFileCutoffDate: today - max(7, history_days + 1) days.
    Files last modified before this are skipped (and their cache entries pruned),
    so refreshes don't re-walk months of stale logs. Returns None on bad input
    (scan everything).
    """
    try:
        days = max(7, int(history_days) + 1)
    except (TypeError, ValueError):
        return None
    cutoff = dt.datetime.now(_LOCAL_TZ) - dt.timedelta(days=days)
    return cutoff.timestamp()


def _too_old(path: str, cutoff: float | None) -> bool:
    """True when the file's mtime is older than the cutoff (so we should skip it)."""
    if cutoff is None:
        return False
    meta = _file_meta(path)
    if not meta:
        return False  # let the normal read path handle missing/unreadable files
    return meta[1] < cutoff


def load_cache_state() -> tuple[dict[str, Any], int | None]:
    """Load the file cache, reporting the revision it was written by if stale.

    A cache written by an older accounting revision is discarded (its parsed
    records are no longer how we count), and the old revision is returned so the
    caller can tell that this run is a recalibration rather than a normal refresh.
    """
    empty = {"version": CACHE_VERSION, "files": {}}
    try:
        with paths.COLLECTOR_CACHE_JSON.open("r", encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        return empty, None
    if not isinstance(cache, dict) or not isinstance(cache.get("files"), dict):
        return empty, None
    version = cache.get("version")
    if version == CACHE_VERSION:
        return cache, None
    stale = version if isinstance(version, int) and version < CACHE_VERSION else None
    return empty, stale


def load_cache() -> dict[str, Any]:
    return load_cache_state()[0]


def save_cache(cache: dict[str, Any]) -> None:
    try:
        paths.ensure_dirs()
        tmp = paths.COLLECTOR_CACHE_JSON.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(paths.COLLECTOR_CACHE_JSON)
    except Exception:
        pass


def _content_fingerprint(path: str, size: int) -> str | None:
    """FNV-1a over the size plus the first and last 4KB (macOS contentFingerprint).

    Size + mtime alone can miss an in-place rewrite that keeps both; sampling the
    ends makes a stale cache hit far less likely for a few bytes of reading.
    """
    chunk_size = 4096
    fnv_offset = 14695981039346656037
    fnv_prime = 1099511628211
    mask = 0xFFFFFFFFFFFFFFFF
    digest = fnv_offset

    def include(data: bytes) -> None:
        nonlocal digest
        for byte in data:
            digest = ((digest ^ byte) * fnv_prime) & mask

    try:
        with open(path, "rb") as f:
            include(int(max(0, size)).to_bytes(8, "little", signed=False))
            include(f.read(chunk_size))
            if size > chunk_size:
                f.seek(size - chunk_size)
                include(f.read(chunk_size))
    except (OSError, OverflowError):
        return None
    return f"{digest:016x}"


def _cache_entry_fresh(
    entry: dict[str, Any] | None, path: str, tool: str, *, full_validation: bool = True
) -> bool:
    """Is this cache entry still a faithful reading of the file on disk?

    Size + mtime is the cheap check; the content fingerprint is the thorough one
    that also catches an in-place rewrite preserving both. Reading 8KB from every
    log file is by far the most expensive part of a refresh, so `full_validation`
    is off for the routine background collections that a fresh checkpoint has
    already vouched for, and on whenever that vouching has expired (see
    `should_skip_collection`), for a manual refresh, or for the CLI.
    """
    meta = _file_meta(path)
    if not meta or not entry or entry.get("tool") != tool:
        return False
    if entry.get("size") != meta[0]:
        return False
    if abs(float(entry.get("mtime", -1.0)) - meta[1]) >= 0.001:
        return False
    if not full_validation:
        return True
    return entry.get("fingerprint") == _content_fingerprint(path, meta[0])


def cached_records(
    cache: dict[str, Any], path: str, tool: str, *, full_validation: bool = True
) -> list[dict[str, Any]] | None:
    entry = cache["files"].get(path)
    if not _cache_entry_fresh(entry, path, tool, full_validation=full_validation):
        return None
    return entry.get("records") or []


def store_records(cache: dict[str, Any], path: str, tool: str, records: list[dict[str, Any]]) -> None:
    meta = _file_meta(path)
    if not meta:
        return
    cache["files"][path] = {
        "tool": tool,
        "size": meta[0],
        "mtime": meta[1],
        "records": records,
        "fingerprint": _content_fingerprint(path, meta[0]),
    }


def cached_codex_scan(
    cache: dict[str, Any], path: str, *, full_validation: bool = True
) -> dict[str, Any] | None:
    entry = cache["files"].get(path)
    if not _cache_entry_fresh(entry, path, "Codex", full_validation=full_validation):
        return None
    scan = entry.get("codex_scan")
    return scan if isinstance(scan, dict) else None


def store_codex_scan(
    cache: dict[str, Any], path: str, scan: dict[str, Any], meta: tuple[int, float]
) -> None:
    """Cache a session scan, but only if the file still looks exactly as scanned.

    A session file being appended to while we read it would otherwise be cached
    in a truncated state and never re-read (its mtime/size having moved on).
    """
    current = _file_meta(path)
    if not current or current != meta:
        return
    fingerprint = _content_fingerprint(path, current[0])
    final = _file_meta(path)
    if not final or final != current:
        return
    cache["files"][path] = {
        "tool": "Codex",
        "size": final[0],
        "mtime": final[1],
        "records": [],
        "codex_scan": scan,
        "fingerprint": fingerprint,
    }


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------


def codex_session_paths() -> list[str]:
    """Every live Codex session log.

    archived_sessions is deliberately excluded: it can hold restored historical
    logs with rewritten timestamps that would inflate totals (macOS 0.1.42).
    """
    pattern = str(Path.home() / ".codex" / "sessions" / "**" / "*.jsonl")
    return sorted(set(glob.glob(pattern, recursive=True)))


def claude_code_session_paths() -> list[str]:
    pattern = str(Path.home() / ".claude" / "projects" / "**" / "*.jsonl")
    return sorted(set(glob.glob(pattern, recursive=True)))


_CODEX_LINE_MARKERS = ("session_meta", "turn_context", "token_count")


def _usage_fingerprint(usage: dict[str, int]) -> str:
    return ":".join(
        str(usage.get(key, 0))
        for key in (
            "total_tokens",
            "input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "cache_creation_input_tokens",
        )
    )


def _codex_diagnostics() -> dict[str, int]:
    return {
        "raw_records": 0,
        "exact_records": 0,
        "legacy_records": 0,
        "duplicate_records": 0,
        "counter_resets": 0,
        "inherited_records": 0,
        "inherited_tokens": 0,
        "skipped_records": 0,
        "unknown_breakdown_records": 0,
    }


def _codex_parent_session_id(payload: dict[str, Any] | None) -> str | None:
    """Session this one was forked/spawned from, if any."""
    if not isinstance(payload, dict):
        return None
    source = payload.get("source")
    if isinstance(source, dict):
        subagent = source.get("subagent")
        if isinstance(subagent, dict):
            thread_spawn = subagent.get("thread_spawn")
            if isinstance(thread_spawn, dict):
                parent = _nonempty(thread_spawn.get("parent_thread_id"))
                if parent:
                    return parent
    return _first_nonempty(payload.get("parent_thread_id"), payload.get("forked_from_id"))


def scan_codex_session_file(path: str) -> dict[str, Any] | None:
    """Read one Codex session log into a compact, cacheable scan.

    Only the three line kinds that carry accounting data are parsed
    (session_meta / turn_context / token_count); everything else -- prompts,
    responses, tool output -- is skipped without being deserialized.
    """
    canonical_session_id: str | None = None
    created_at: str | None = None
    parent_session_id: str | None = None
    current_model = "unknown"
    events: list[dict[str, Any]] = []
    relevant_line_number = 0

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not any(marker in line for marker in _CODEX_LINE_MARKERS):
                    continue
                relevant_line_number += 1
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                payload = obj.get("payload")
                obj_type = obj.get("type")

                if obj_type == "session_meta" and canonical_session_id is None:
                    session_id = _nonempty((payload or {}).get("id")) if isinstance(payload, dict) else None
                    if session_id:
                        canonical_session_id = session_id
                        created_at = _first_nonempty(
                            obj.get("timestamp"),
                            (payload or {}).get("timestamp") if isinstance(payload, dict) else None,
                        )
                        parent_session_id = _codex_parent_session_id(payload)
                if obj_type == "turn_context" and isinstance(payload, dict):
                    current_model = model_key(payload.get("model") or current_model)
                if obj_type != "event_msg" or not isinstance(payload, dict):
                    continue
                if payload.get("type") != "token_count":
                    continue
                info = payload.get("info")
                if not isinstance(info, dict):
                    continue

                cumulative_raw = info.get("total_token_usage")
                last_raw = info.get("last_token_usage")
                events.append(
                    {
                        "timestamp": _nonempty(obj.get("timestamp")),
                        "model": current_model,
                        "cumulative_present": "total_token_usage" in info,
                        "cumulative": (
                            normalize_codex_usage(cumulative_raw)
                            if isinstance(cumulative_raw, dict)
                            else None
                        ),
                        "last": (
                            normalize_codex_usage(last_raw) if isinstance(last_raw, dict) else None
                        ),
                        "model_context_window": _int_value(info.get("model_context_window")),
                        "line_number": relevant_line_number,
                    }
                )
    except OSError:
        return None

    return {
        "canonical_session_id": canonical_session_id or Path(path).stem,
        "created_at": created_at,
        "parent_session_id": parent_session_id,
        "source_path": path,
        "events": events,
    }


def _stable_codex_scan(path: str) -> tuple[dict[str, Any], bool, tuple[int, float]] | None:
    """Scan plus a flag for whether the file held still while we read it."""
    before = _file_meta(path)
    if not before:
        return None
    scan = scan_codex_session_file(path)
    if scan is None:
        return None
    after = _file_meta(path)
    if not after:
        return None
    return scan, before == after, after


def _codex_fork_anchor(
    scan: dict[str, Any], scans_by_session: dict[str, dict[str, Any]]
) -> dict[str, int] | None:
    """The parent's cumulative counter at the moment this session forked off it.

    A forked/subagent session inherits its parent's running totals, so its first
    cumulative reading is not all new usage. Anchoring at the parent's last
    reading before the fork keeps the inherited part from being counted twice.
    """
    parent_id = scan.get("parent_session_id")
    if not parent_id:
        return None
    parent = scans_by_session.get(parent_id)
    if not parent:
        return None
    child_created_at = parse_iso(scan.get("created_at"))
    if not child_created_at:
        return None

    anchor: dict[str, int] | None = None
    for event in parent.get("events") or []:
        if not event.get("cumulative_present"):
            continue
        usage = event.get("cumulative")
        if not usage or usage.get("total_tokens", 0) <= 0:
            continue
        timestamp = parse_iso(event.get("timestamp"))
        if not timestamp or timestamp > child_created_at:
            continue
        anchor = usage
    return anchor


def _codex_breakdown_consistent(usage: dict[str, int], total: int) -> bool:
    """True when the per-bucket split can actually add up to ``total``."""
    values = [
        usage.get("input_tokens", 0),
        usage.get("output_tokens", 0),
        usage.get("cache_creation_input_tokens", 0),
        usage.get("cache_read_input_tokens", 0),
        usage.get("reasoning_output_tokens", 0),
    ]
    if any(value < 0 for value in values):
        return False
    if usage.get("input_tokens", 0) + usage.get("output_tokens", 0) != total:
        return False
    if (
        usage.get("cache_creation_input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
        > usage.get("input_tokens", 0)
    ):
        return False
    return usage.get("reasoning_output_tokens", 0) <= usage.get("output_tokens", 0)


def _codex_context_window_sentinel(event: dict[str, Any]) -> bool:
    """A 'here is the context window' event, not real usage.

    Codex emits a token_count whose cumulative total equals the model context
    window with every bucket zeroed. Treating that as a counter reset would
    invent a whole context window of tokens.
    """
    current = event.get("cumulative")
    if not current:
        return False
    if any(
        current.get(key, 0) != 0
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "reasoning_output_tokens",
        )
    ):
        return False
    last_total = (event.get("last") or {}).get("total_tokens", 0)
    window = event.get("model_context_window", 0)
    return last_total == 0 and window > 0 and current.get("total_tokens", 0) == window


def _codex_credible_reset(
    index: int,
    events: list[dict[str, Any]],
    current: dict[str, int],
    previous: dict[str, int],
) -> bool:
    """Did the session's counter genuinely restart, or is this reading garbage?

    A real restart is corroborated either by the event's own last_token_usage
    matching the new total, or by the counter continuing to climb from the new
    (lower) base afterwards.
    """
    last = events[index].get("last")
    current_total = current.get("total_tokens", 0)
    if (
        last
        and last.get("total_tokens", 0) == current_total
        and _codex_breakdown_consistent(last, current_total)
    ):
        return True
    for candidate in events[index + 1 :]:
        if not candidate.get("cumulative_present"):
            continue
        nxt = candidate.get("cumulative")
        if not nxt or nxt.get("total_tokens", 0) <= 0:
            continue
        next_total = nxt["total_tokens"]
        if next_total == current_total:
            continue
        return next_total > current_total and next_total < previous.get("total_tokens", 0)
    return False


def _codex_increment_usage(
    current: dict[str, int],
    previous: dict[str, int] | None,
    last: dict[str, int] | None,
    total: int,
) -> tuple[dict[str, int], bool]:
    """Split one delta into buckets, falling back to a total-only record."""
    if (
        last
        and last.get("total_tokens", 0) == total
        and _codex_breakdown_consistent(last, total)
    ):
        result = dict(last)
        result["total_tokens"] = total
        return result, True

    base = previous or empty_usage()
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "reasoning_output_tokens",
    )
    if any(current.get(key, 0) < base.get(key, 0) for key in keys):
        unknown = empty_usage()
        unknown["total_tokens"] = total
        return unknown, False

    result = {key: current.get(key, 0) - base.get(key, 0) for key in keys}
    result["total_tokens"] = total
    if not _codex_breakdown_consistent(result, total):
        unknown = empty_usage()
        unknown["total_tokens"] = total
        return unknown, False
    return result, True


def _codex_usage_record(
    scan: dict[str, Any],
    event: dict[str, Any],
    day: str,
    usage: dict[str, int],
    request_id: str,
    data_source: str,
) -> dict[str, Any]:
    return {
        "date": day,
        "timestamp": event.get("timestamp"),
        "tool": "Codex",
        "model": event.get("model") or "unknown",
        "usage": usage,
        "source": "codex-rollout",
        "request_id": request_id,
        "session_id": scan.get("canonical_session_id"),
        "source_path": scan.get("source_path"),
        "line_number": event.get("line_number"),
        "data_source": data_source,
    }


def codex_delta_records(
    scan: dict[str, Any],
    parent_anchor: dict[str, int] | None,
    seen_request_ids: set[str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Turn one session's cumulative readings into per-turn usage records.

    Codex reports ``total_token_usage`` as a running total for the session, so
    each turn's usage is the difference between consecutive readings. Summing
    ``last_token_usage`` instead (what this port did before macOS 0.1.45) drifts
    from the session's own totals whenever events repeat, the counter restarts,
    or a subagent session inherits its parent's totals.
    """
    events: list[dict[str, Any]] = scan.get("events") or []
    diagnostics = _codex_diagnostics()
    diagnostics["raw_records"] = len(events)
    records: list[dict[str, Any]] = []
    session_id = scan.get("canonical_session_id") or ""

    if not any(event.get("cumulative_present") for event in events):
        # Older sessions only ever reported per-turn usage.
        for event in events:
            usage = event.get("last")
            timestamp = event.get("timestamp")
            day = date_from_iso(timestamp)
            if not usage or usage.get("total_tokens", 0) <= 0 or not timestamp or not day:
                diagnostics["skipped_records"] += 1
                continue
            request_id = f"codex:legacy:{session_id}:{timestamp}:{_usage_fingerprint(usage)}"
            if request_id in seen_request_ids:
                diagnostics["duplicate_records"] += 1
                continue
            seen_request_ids.add(request_id)
            records.append(
                _codex_usage_record(
                    scan, event, day, usage, request_id, "codex_last_usage_legacy_estimate"
                )
            )
            diagnostics["legacy_records"] += 1
            if not _codex_breakdown_consistent(usage, usage["total_tokens"]):
                diagnostics["unknown_breakdown_records"] += 1
        return records, diagnostics

    start_index = 0
    previous: dict[str, int] | None = None
    if parent_anchor and parent_anchor.get("total_tokens", 0) > 0:
        anchor_index = next(
            (
                i
                for i, event in enumerate(events)
                if event.get("cumulative_present") and event.get("cumulative") == parent_anchor
            ),
            None,
        )
        if anchor_index is not None:
            previous = parent_anchor
            start_index = anchor_index + 1
            diagnostics["inherited_records"] = len(
                [e for e in events[: anchor_index + 1] if e.get("cumulative_present")]
            )
            diagnostics["inherited_tokens"] = parent_anchor["total_tokens"]

    epoch = 0
    for index in range(start_index, len(events)):
        event = events[index]
        if not event.get("cumulative_present"):
            diagnostics["skipped_records"] += 1
            continue
        current = event.get("cumulative")
        timestamp = event.get("timestamp")
        day = date_from_iso(timestamp)
        if not current or current.get("total_tokens", 0) <= 0 or not timestamp or not day:
            diagnostics["skipped_records"] += 1
            continue

        current_total = current["total_tokens"]
        is_reset = False
        if previous is not None:
            previous_total = previous.get("total_tokens", 0)
            if current_total == previous_total:
                diagnostics["duplicate_records"] += 1
                continue
            if current_total > previous_total:
                delta_total = current_total - previous_total
            elif _codex_context_window_sentinel(event):
                diagnostics["skipped_records"] += 1
                continue
            elif _codex_credible_reset(index, events, current, previous):
                epoch += 1
                diagnostics["counter_resets"] += 1
                delta_total = current_total
                is_reset = True
            else:
                diagnostics["skipped_records"] += 1
                continue
        else:
            delta_total = current_total

        if delta_total <= 0:
            continue
        usage, known_breakdown = _codex_increment_usage(
            current, None if is_reset else previous, event.get("last"), delta_total
        )
        request_id = f"codex:cumulative:{session_id}:{epoch}:{current_total}"
        if request_id in seen_request_ids:
            diagnostics["duplicate_records"] += 1
            previous = current
            continue
        seen_request_ids.add(request_id)
        records.append(
            _codex_usage_record(
                scan,
                event,
                day,
                usage,
                request_id,
                "codex_total_usage_delta"
                if known_breakdown
                else "codex_total_usage_delta_unknown_breakdown",
            )
        )
        diagnostics["exact_records"] += 1
        if not known_breakdown:
            diagnostics["unknown_breakdown_records"] += 1
        previous = current

    return records, diagnostics


def collect_codex(
    cache: dict[str, Any],
    live_paths: set[str],
    modified_since: float | None = None,
    *,
    full_validation: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    paths_list = [p for p in codex_session_paths() if not _too_old(p, modified_since)]
    scans: list[dict[str, Any]] = []

    for path in paths_list:
        live_paths.add(path)
        cached = cached_codex_scan(cache, path, full_validation=full_validation)
        if cached is not None:
            scans.append(cached)
            continue

        result = _stable_codex_scan(path)
        if result is None:
            continue
        scan, is_stable, meta = result
        if not is_stable:
            retry = _stable_codex_scan(path)
            if retry is not None:
                scan, is_stable, meta = retry
        scans.append(scan)
        if is_stable:
            store_codex_scan(cache, path, scan, meta)

    scans_by_session: dict[str, dict[str, Any]] = {}
    for scan in scans:
        scans_by_session.setdefault(scan.get("canonical_session_id") or "", scan)

    records: list[dict[str, Any]] = []
    diagnostics = _codex_diagnostics()
    seen_request_ids: set[str] = set()
    for scan in sorted(scans, key=lambda s: s.get("source_path") or ""):
        anchor = _codex_fork_anchor(scan, scans_by_session)
        scan_records, scan_diagnostics = codex_delta_records(scan, anchor, seen_request_ids)
        records.extend(scan_records)
        for key, value in scan_diagnostics.items():
            diagnostics[key] += value

    if records:
        return records, _codex_source_meta(records, diagnostics, len(paths_list))

    fallback_records = collect_codex_from_threads()
    return fallback_records, {
        "status": "fallback_threads" if fallback_records else "missing",
        "files": len(paths_list),
        "records": len(fallback_records),
        "accounting_revision": CODEX_ACCOUNTING_REVISION,
    }


def _codex_source_meta(
    records: list[dict[str, Any]], diagnostics: dict[str, int], files: int
) -> dict[str, Any]:
    breakdown = empty_usage()
    for record in records:
        add_usage(breakdown, record["usage"])
    uncached_input = max(
        0,
        breakdown["input_tokens"]
        - breakdown["cache_read_input_tokens"]
        - breakdown["cache_creation_input_tokens"],
    )
    return {
        "status": "ok",
        "files": files,
        "records": len(records),
        "raw_records": diagnostics["raw_records"],
        "deduped_records": diagnostics["duplicate_records"] + diagnostics["inherited_records"],
        "skipped_records": diagnostics["skipped_records"],
        "strategy": "total_token_usage_delta_v6_with_legacy_fallback",
        "exact_records": diagnostics["exact_records"],
        "legacy_records": diagnostics["legacy_records"],
        "duplicate_records": diagnostics["duplicate_records"],
        "counter_resets": diagnostics["counter_resets"],
        "inherited_records": diagnostics["inherited_records"],
        "inherited_tokens": diagnostics["inherited_tokens"],
        "unknown_breakdown_records": diagnostics["unknown_breakdown_records"],
        "accounting_revision": CODEX_ACCOUNTING_REVISION,
        "token_breakdown": {
            "processed_tokens": breakdown["total_tokens"],
            "input_tokens": breakdown["input_tokens"],
            "cached_input_tokens": breakdown["cache_read_input_tokens"],
            "uncached_input_tokens": uncached_input,
            "output_tokens": breakdown["output_tokens"],
            "reasoning_tokens": breakdown["reasoning_output_tokens"],
        },
    }


def collect_codex_from_threads() -> list[dict[str, Any]]:
    home = Path.home()
    db_candidates = [
        home / ".codex" / "state_5.sqlite",
        home / ".codex" / "sqlite" / "state_5.sqlite",
    ]
    db_path = next((p for p in db_candidates if p.exists()), None)
    if not db_path:
        return []

    records: list[dict[str, Any]] = []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = con.cursor()
        for created_at, model, tokens_used in cur.execute(
            "select created_at, model, tokens_used from threads where tokens_used > 0"
        ):
            day = date_from_epoch(created_at)
            if not day:
                continue
            usage = empty_usage()
            usage["total_tokens"] = int(tokens_used or 0)
            records.append(
                {
                    "date": day,
                    "timestamp": None,
                    "tool": "Codex",
                    "model": model_key(model),
                    "usage": usage,
                    "source": "codex-threads",
                }
            )
        con.close()
    except Exception:
        return []
    return records


def _claude_identity(
    obj: dict[str, Any], message: dict[str, Any], path: str, line_no: int
) -> dict[str, Any]:
    """Identity for one Claude Code response line (mirrors macOS 0.1.42).

    Returns the per-response dedup ``key`` plus the request/response/session ids
    used later for cross-source dedup against CC Switch proxy rows. Key precedence:
    response id (message.id) -> request id (requestId/request_id) -> per-line uuid
    -> file+line, so distinct rows never collapse together.
    """
    response_id = _nonempty(message.get("id"))
    request_id = _first_nonempty(
        obj.get("requestId"),
        obj.get("request_id"),
        message.get("requestId"),
        message.get("request_id"),
    )
    session_id = _first_nonempty(
        obj.get("sessionId"), obj.get("session_id"), obj.get("sessionID")
    )
    uuid = _nonempty(obj.get("uuid"))
    if response_id:
        key = f"response:{response_id}"
    elif request_id:
        key = f"request:{request_id}"
    elif uuid:
        key = f"uuid:{uuid}"
    else:
        key = f"line:{path}:{line_no}"
    return {
        "key": key,
        "request_id": request_id,
        "response_id": response_id,
        "session_id": session_id,
    }


def _claude_candidate_preferred(candidate: dict[str, Any], other: dict[str, Any]) -> bool:
    """Pick the better of two records sharing a response key (macOS 0.1.32).

    Prefer the one with a stop_reason (the completed response), then the later
    timestamp, then the later line.
    """
    if candidate["has_stop_reason"] != other["has_stop_reason"]:
        return candidate["has_stop_reason"]
    if candidate["timestamp"] != other["timestamp"]:
        return (candidate["timestamp"] or "") > (other["timestamp"] or "")
    return candidate["line_no"] > other["line_no"]


def collect_claude_code(
    cache: dict[str, Any],
    live_paths: set[str],
    modified_since: float | None = None,
    *,
    full_validation: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    paths_list = [
        p for p in claude_code_session_paths() if not _too_old(p, modified_since)
    ]
    records: list[dict[str, Any]] = []

    for path in paths_list:
        live_paths.add(path)
        cached = cached_records(
            cache, path, "Claude Code", full_validation=full_validation
        )
        if cached is not None:
            records.extend(cached)
            continue

        # Claude Code logs every assistant content block of one response on its
        # own line (thinking, text, each tool_use) -- all sharing one message.id
        # and identical usage totals. Counting each line double-counts tokens, so
        # we dedupe per response and keep the most complete record (the final one
        # carries stop_reason). Matches macOS 0.1.32 UsageCollector dedupe.
        responses: dict[str, dict[str, Any]] = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line_no, line in enumerate(f, 1):
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("type") != "assistant":
                        continue
                    message = obj.get("message")
                    if not isinstance(message, dict):
                        continue
                    usage = normalize_usage(message.get("usage"))
                    if usage["total_tokens"] <= 0:
                        continue
                    day = date_from_iso(obj.get("timestamp"))
                    if not day:
                        continue
                    identity = _claude_identity(obj, message, path, line_no)
                    candidate = {
                        "has_stop_reason": bool(
                            str(message.get("stop_reason") or "").strip()
                        ),
                        "timestamp": obj.get("timestamp"),
                        "line_no": line_no,
                        "record": {
                            "date": day,
                            "timestamp": obj.get("timestamp"),
                            "tool": "Claude Code",
                            "model": model_key(message.get("model")),
                            "usage": usage,
                            "source": "claude-jsonl",
                            "request_id": identity["request_id"],
                            "response_id": identity["response_id"],
                            "session_id": identity["session_id"],
                        },
                    }
                    key = identity["key"]
                    existing = responses.get(key)
                    if existing is None or _claude_candidate_preferred(candidate, existing):
                        responses[key] = candidate
        except Exception:
            # Don't cache a partial/failed read; try again next refresh.
            continue

        file_records = [c["record"] for c in responses.values()]
        store_records(cache, path, "Claude Code", file_records)
        records.extend(file_records)

    return records, {
        "status": "ok" if records else "missing",
        "files": len(paths_list),
        "records": len(records),
    }


def collect_workbuddy(
    cache: dict[str, Any],
    live_paths: set[str],
    modified_since: float | None = None,
    *,
    full_validation: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """WorkBuddy usage (real, from ~/.workbuddy session logs), cached per file.

    One usage line per model response, keyed by its message id. The key is also
    applied ACROSS files so a forked session replaying old lines is not counted
    twice.
    """
    paths_list = [p for p in workbuddy.session_paths() if not _too_old(p, modified_since)]
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in paths_list:
        live_paths.add(path)
        file_records = cached_records(
            cache, path, workbuddy.TOOL_NAME, full_validation=full_validation
        )
        if file_records is None:
            try:
                file_records = workbuddy.scan_session_file(path)
            except Exception:
                # Don't cache a partial/failed read; try again next refresh.
                continue
            store_records(cache, path, workbuddy.TOOL_NAME, file_records)
        for record in file_records:
            response_id = record.get("response_id")
            if response_id:
                if response_id in seen:
                    continue
                seen.add(response_id)
            records.append(record)
    return records, {
        "status": "ok" if records else "missing",
        "files": len(paths_list),
        "records": len(records),
    }


def _cc_switch_tool_name(app_type: str | None) -> str:
    """Map a CC Switch app_type to a display tool name (mirrors macOS)."""
    value = (app_type or "unknown").strip()
    normalized = value.lower()
    if normalized == "claude":
        return "Claude Code via CC Switch"
    if normalized == "codex":
        return "Codex via CC Switch"
    if normalized == "gemini":
        return "Gemini via CC Switch"
    label = value if value else "unknown"
    return f"{label} via CC Switch (experimental)"


def _cc_switch_db_path() -> Path | None:
    """Locate the CC Switch SQLite DB across Mac- and Windows-style locations."""
    candidates = [Path.home() / ".cc-switch" / "cc-switch.db"]
    for env in ("APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / "cc-switch" / "cc-switch.db")
    return next((p for p in candidates if p.exists()), None)


# The token + bucketing columns we genuinely need. CC Switch's schema varies
# across versions/platforms (e.g. the Windows build omits pricing_model and
# data_source that macOS 0.1.28 assumes), so we require only the essentials and
# adapt the query to whatever optional columns are present.
_CC_SWITCH_REQUIRED_COLUMNS = {
    "app_type",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "status_code",
    "created_at",
}


def _cc_switch_query(available: set[str]) -> str:
    """Build the proxy_request_logs query for the columns that actually exist."""
    # Prefer pricing_model, then model, then request_model — whichever exist.
    model_cols = [c for c in ("pricing_model", "model", "request_model") if c in available]
    if model_cols:
        model_expr = (
            "coalesce("
            + ", ".join(f"nullif({c}, '')" for c in model_cols)
            + ", 'unknown') as display_model"
        )
    else:
        model_expr = "'unknown' as display_model"

    cost_expr = (
        "cast(coalesce(nullif(total_cost_usd, ''), '0') as real) as total_cost_usd"
        if "total_cost_usd" in available
        else "0.0 as total_cost_usd"
    )

    # Only filter on data_source when CC Switch records it.
    data_source_clause = (
        "coalesce(data_source, 'proxy') = 'proxy' and "
        if "data_source" in available
        else ""
    )
    order = "order by created_at, request_id" if "request_id" in available else "order by created_at"

    # Identity columns power cross-source dedup (native vs proxy). Alias to a
    # constant when the column is absent so the row always exposes the key.
    rid_expr = "request_id" if "request_id" in available else "null"
    sid_expr = "session_id" if "session_id" in available else "null"
    ds_expr = "data_source" if "data_source" in available else "null"
    # How input_tokens should be read for cache-inclusive app types (macOS 0.1.45).
    semantics_expr = (
        "coalesce(input_token_semantics, 0)" if "input_token_semantics" in available else "0"
    )

    return f"""
    select
        created_at,
        app_type,
        {rid_expr} as request_id,
        {sid_expr} as session_id,
        {ds_expr} as data_source,
        {semantics_expr} as input_token_semantics,
        {model_expr},
        coalesce(input_tokens, 0) as input_tokens,
        coalesce(output_tokens, 0) as output_tokens,
        coalesce(cache_read_tokens, 0) as cache_read_tokens,
        coalesce(cache_creation_tokens, 0) as cache_creation_tokens,
        {cost_expr}
    from proxy_request_logs
    where {data_source_clause}status_code >= 200
        and status_code < 300
        and (
            coalesce(input_tokens, 0)
            + coalesce(output_tokens, 0)
            + coalesce(cache_read_tokens, 0)
            + coalesce(cache_creation_tokens, 0)
        ) > 0
    {order}
    """


# app_types whose proxy rows report input_tokens INCLUSIVE of the cache buckets.
_CC_SWITCH_CACHE_INCLUSIVE_APP_TYPES = {"codex", "gemini", "grokbuild"}


def cc_switch_fresh_input_tokens(
    raw_input_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
    app_type: str | None,
    input_token_semantics: int,
) -> int:
    """Input tokens with any cached portion removed (macOS 0.1.45).

    CC Switch has shipped three different meanings for input_tokens on
    cache-inclusive app types, flagged by input_token_semantics. Counting the
    cache buckets on top of an already-inclusive input would double-count them.
    """
    raw_input = max(0, raw_input_tokens)
    cache_read = max(0, cache_read_tokens)
    cache_creation = max(0, cache_creation_tokens)
    normalized = (app_type or "").strip().lower()
    if normalized not in _CC_SWITCH_CACHE_INCLUSIVE_APP_TYPES:
        return raw_input

    if input_token_semantics == 2:
        # FRESH: input already excludes both cache buckets.
        return raw_input
    if input_token_semantics == 1 and raw_input >= cache_read + cache_creation:
        # TOTAL: input includes both cache buckets.
        return raw_input - cache_read - cache_creation
    if input_token_semantics == 0 and raw_input >= cache_read:
        # LEGACY: cache reads were included, cache writes were separate.
        return raw_input - cache_read
    # Malformed or future semantics stay conservative instead of going negative.
    return raw_input


def collect_cc_switch_proxy(
    database: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read CC Switch proxy usage from its SQLite log (macOS 0.1.20+ parity).

    CC Switch routes Claude/Codex/Gemini traffic through a local proxy and logs
    per-request token counts. We read the proxy_request_logs table read-only and
    map each successful, non-empty request to a usage record. The query adapts to
    the installed CC Switch schema (optional pricing_model / data_source /
    total_cost_usd columns). Returns (records, source_meta); never raises
    (missing/locked DB -> empty + status).
    """
    db_path = database or _cc_switch_db_path()
    if not db_path or not db_path.exists():
        return [], {"status": "missing_db", "files": 0, "records": 0}

    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except Exception:
        return [], {"status": "unreadable_db", "files": 1, "records": 0}

    try:
        con.row_factory = sqlite3.Row
        try:
            cols = con.execute("pragma table_info(proxy_request_logs)").fetchall()
        except Exception:
            return [], {"status": "schema_unreadable", "files": 1, "records": 0}
        if not cols:
            return [], {"status": "missing_table", "files": 1, "records": 0}
        available = {row["name"] for row in cols}
        if not _CC_SWITCH_REQUIRED_COLUMNS.issubset(available):
            return [], {"status": "schema_mismatch", "files": 1, "records": 0}

        try:
            rows = con.execute(_cc_switch_query(available)).fetchall()
        except Exception:
            return [], {"status": "query_failed", "files": 1, "records": 0}

        records: list[dict[str, Any]] = []
        for row in rows:
            day = date_from_epoch(row["created_at"])
            if not day:
                continue
            app_type = row["app_type"]
            cache_read_tokens = _int_value(row["cache_read_tokens"])
            cache_creation_tokens = _int_value(row["cache_creation_tokens"])
            fresh_input_tokens = cc_switch_fresh_input_tokens(
                _int_value(row["input_tokens"]),
                cache_read_tokens,
                cache_creation_tokens,
                app_type,
                _int_value(row["input_token_semantics"]),
            )
            usage = canonical_usage_counts(
                fresh_input_tokens,
                _int_value(row["output_tokens"]),
                cache_creation_tokens,
                cache_read_tokens,
                input_includes_cached_tokens=False,
            )
            if usage["total_tokens"] <= 0:
                continue
            try:
                cost = float(row["total_cost_usd"] or 0.0)
            except (TypeError, ValueError):
                cost = 0.0
            records.append(
                {
                    "date": day,
                    # ISO timestamp (from created_at) lets cross-source dedup match
                    # proxy rows against native records by time proximity.
                    "timestamp": iso_from_epoch(row["created_at"]),
                    "tool": _cc_switch_tool_name(app_type),
                    "model": model_key(row["display_model"]),
                    "usage": usage,
                    "source": "cc-switch-proxy",
                    # CC Switch logs the real billed cost; aggregate() uses it
                    # verbatim instead of estimating from the pricing table.
                    "cost": cost,
                    "request_id": _nonempty(row["request_id"]),
                    "session_id": _nonempty(row["session_id"]),
                    "data_source": _nonempty(row["data_source"]),
                }
            )
    finally:
        try:
            con.close()
        except Exception:
            pass

    return records, {
        "status": "ok" if records else "missing_valid_rows",
        "files": 1,
        "records": len(records),
    }


# ---------------------------------------------------------------------------
# Cross-source dedup (native logs vs CC Switch proxy)
#
# When the user routes Claude Code / Codex traffic through the CC Switch local
# proxy, the same request is logged twice: once in the native JSONL logs and once
# in the proxy DB. Counting both double-counts tokens. We drop the proxy copy
# when it matches a native record (keeping the native one, enriched with the
# proxy's real billed cost). Gemini-via-proxy has no native source, so it is
# always kept. Mirrors macOS 0.1.42 deduplicateCrossSource.
# ---------------------------------------------------------------------------


def _tool_family(tool: str | None) -> str | None:
    value = (tool or "").lower()
    if "claude" in value:
        return "claude"
    if "codex" in value:
        return "codex"
    if "gemini" in value:
        return "gemini"
    return None


def _canonical_model(value: str | None) -> str:
    return (value or "").strip().lower().replace("_", "-")


def _models_compatible(lhs: str | None, rhs: str | None) -> bool:
    left = _canonical_model(lhs)
    right = _canonical_model(rhs)
    if left == right:
        return True
    if left == "unknown" or right == "unknown":
        return False
    if min(len(left), len(right)) < 8:
        return False
    return left in right or right in left


def _token_values_close(lhs: int, rhs: int) -> bool:
    if lhs == rhs:
        return True
    baseline = max(lhs, rhs)
    if baseline <= 0:
        return True
    tolerance = max(4, math.ceil(baseline * 0.01))
    return abs(lhs - rhs) <= tolerance


def _usage_vectors_close(lhs: dict[str, int], rhs: dict[str, int]) -> bool:
    if not _token_values_close(lhs.get("total_tokens", 0), rhs.get("total_tokens", 0)):
        return False
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "reasoning_output_tokens",
    ):
        left = lhs.get(key, 0)
        right = rhs.get(key, 0)
        if left == 0 and right == 0:
            continue
        if not _token_values_close(left, right):
            return False
    return True


def _timestamps_close(lhs: str | None, rhs: str | None, seconds: float) -> bool:
    left = parse_iso(lhs)
    right = parse_iso(rhs)
    if not left or not right:
        return False
    return abs((left - right).total_seconds()) <= seconds


def _usage_vectors_close_records(proxy: dict[str, Any], native: dict[str, Any]) -> bool:
    """Compare a proxy row's counts against a native record's counts.

    Native Codex reports cached input as a subset of input, while CC Switch has
    emitted input both inclusive and exclusive of it, so for Codex both readings
    are accepted rather than rewriting either source's stored numbers.
    """
    if _tool_family(proxy.get("tool")) != "codex" or _tool_family(native.get("tool")) != "codex":
        return _usage_vectors_close(proxy["usage"], native["usage"])

    p = proxy["usage"]
    n = native["usage"]
    for key in ("output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        if not _token_values_close(p.get(key, 0), n.get(key, 0)):
            return False

    native_uncached_input = max(0, n.get("input_tokens", 0) - n.get("cache_read_input_tokens", 0))
    if not (
        _token_values_close(p.get("input_tokens", 0), n.get("input_tokens", 0))
        or _token_values_close(p.get("input_tokens", 0), native_uncached_input)
    ):
        return False

    proxy_processed_candidates = (
        p.get("input_tokens", 0) + p.get("output_tokens", 0),
        p.get("input_tokens", 0)
        + p.get("cache_read_input_tokens", 0)
        + p.get("cache_creation_input_tokens", 0)
        + p.get("output_tokens", 0),
    )
    return any(
        _token_values_close(candidate, n.get("total_tokens", 0))
        for candidate in proxy_processed_candidates
    )


def _is_same_dedupe_domain(proxy: dict[str, Any], native: dict[str, Any]) -> bool:
    if proxy.get("date") != native.get("date"):
        return False
    proxy_family = _tool_family(proxy.get("tool"))
    native_family = _tool_family(native.get("tool"))
    if not proxy_family or proxy_family != native_family:
        return False
    return native.get("source") != "cc-switch-proxy"


def _has_exact_identity_match(proxy: dict[str, Any], native: dict[str, Any]) -> bool:
    """The two rows carry a shared request/response id."""
    proxy_ids = {v for v in (proxy.get("request_id"), proxy.get("response_id")) if v}
    native_ids = {v for v in (native.get("request_id"), native.get("response_id")) if v}
    return bool(proxy_ids & native_ids)


def _has_session_identity_match(proxy: dict[str, Any], native: dict[str, Any]) -> bool:
    """Same session, near-simultaneous, same model, same token vector.

    Similar timing/model/token vectors ALONE are not proof of identity --
    concurrent requests can legitimately look the same -- so a shared session is
    the minimum correlation when request ids are unavailable (macOS 0.1.45
    dropped the session-less variant this port used before).
    """
    proxy_session = _nonempty(proxy.get("session_id"))
    native_session = _nonempty(native.get("session_id"))
    return bool(
        proxy_session
        and native_session
        and proxy_session == native_session
        and _timestamps_close(proxy.get("timestamp"), native.get("timestamp"), 10)
        and _models_compatible(proxy.get("model"), native.get("model"))
        and _usage_vectors_close_records(proxy, native)
    )


def _is_deduplicable_proxy(record: dict[str, Any]) -> bool:
    if record.get("source") != "cc-switch-proxy":
        return False
    return _tool_family(record.get("tool")) in ("claude", "codex")


def _unique_dedupe_pairs(
    proxy_indices: list[int],
    native_indices: list[int],
    matches,
) -> list[tuple[int, int]]:
    """Pair proxy rows to native records only where the match is unambiguous.

    A proxy row that matches two native records (or a native record claimed by
    two proxy rows) tells us nothing about which is the duplicate, so neither is
    dropped -- over-counting is recoverable, silently deleting real usage is not.
    """
    candidates_by_proxy: dict[int, list[int]] = {}
    proxy_count_by_native: dict[int, int] = defaultdict(int)
    for proxy_index in proxy_indices:
        candidates = [n for n in native_indices if matches(proxy_index, n)]
        candidates_by_proxy[proxy_index] = candidates
        for native_index in candidates:
            proxy_count_by_native[native_index] += 1

    pairs: list[tuple[int, int]] = []
    for proxy_index in proxy_indices:
        candidates = candidates_by_proxy.get(proxy_index) or []
        if len(candidates) != 1:
            continue
        native_index = candidates[0]
        if proxy_count_by_native[native_index] != 1:
            continue
        pairs.append((proxy_index, native_index))
    return pairs


def _apply_dedupe_pairs(
    pairs: list[tuple[int, int]],
    proxy_records: list[dict[str, Any]],
    enriched: list[dict[str, Any]],
    matched_proxy: set[int],
    matched_native: set[int],
) -> None:
    for proxy_index, native_index in pairs:
        current = enriched[native_index]
        proxy_cost = proxy_records[proxy_index].get("cost")
        if current.get("cost") is None and proxy_cost and proxy_cost > 0:
            enriched[native_index] = {**current, "cost": float(proxy_cost)}
        matched_proxy.add(proxy_index)
        matched_native.add(native_index)


def deduplicate_cross_source(
    native_records: list[dict[str, Any]], proxy_records: list[dict[str, Any]]
) -> dict[str, Any]:
    """Drop CC Switch proxy records that duplicate a native log record.

    Returns {records, raw_proxy, kept_proxy, deduped_proxy}. The native copy is
    kept (enriched with the proxy's real billed cost when the native record has
    none); non-duplicate and non-deduplicable proxy rows are kept as-is. Matching
    runs in two passes -- shared request ids first, then same-session identity --
    and each pass only pairs rows one-to-one (macOS 0.1.45).
    """
    enriched = list(native_records)
    matched_proxy: set[int] = set()
    matched_native: set[int] = set()
    deduplicable = [i for i, r in enumerate(proxy_records) if _is_deduplicable_proxy(r)]
    native_indices = list(range(len(native_records)))

    def same_domain(proxy_index: int, native_index: int) -> bool:
        return _is_same_dedupe_domain(proxy_records[proxy_index], native_records[native_index])

    exact_pairs = _unique_dedupe_pairs(
        deduplicable,
        native_indices,
        lambda p, n: same_domain(p, n)
        and _has_exact_identity_match(proxy_records[p], native_records[n]),
    )
    _apply_dedupe_pairs(exact_pairs, proxy_records, enriched, matched_proxy, matched_native)

    session_pairs = _unique_dedupe_pairs(
        [i for i in deduplicable if i not in matched_proxy],
        [i for i in native_indices if i not in matched_native],
        lambda p, n: same_domain(p, n)
        and _has_session_identity_match(proxy_records[p], native_records[n]),
    )
    _apply_dedupe_pairs(session_pairs, proxy_records, enriched, matched_proxy, matched_native)

    kept_proxy = [r for i, r in enumerate(proxy_records) if i not in matched_proxy]
    return {
        "records": enriched + kept_proxy,
        "raw_proxy": len(proxy_records),
        "kept_proxy": len(kept_proxy),
        "deduped_proxy": len(matched_proxy),
    }


def _annotate_cc_switch_meta(
    meta: dict[str, Any], dedup: dict[str, Any]
) -> dict[str, Any]:
    """Record the cross-source dedup outcome on the CC Switch source meta."""
    annotated = dict(meta)
    annotated["raw_records"] = dedup["raw_proxy"]
    annotated["deduped_records"] = dedup["deduped_proxy"]
    annotated["strategy"] = "request_level_dedupe"
    annotated["records"] = dedup["kept_proxy"]
    if (
        meta.get("status") == "ok"
        and dedup["raw_proxy"] > 0
        and dedup["kept_proxy"] == 0
        and dedup["deduped_proxy"] > 0
    ):
        annotated["status"] = "all_deduped"
    return annotated


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def aggregate(records: list[dict[str, Any]], pricing: dict[str, Any]) -> dict[str, Any]:
    daily_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"date": "", "tools": {}, "total_tokens": 0, "cost": 0.0}
    )
    tool_map: dict[str, dict[str, Any]] = defaultdict(lambda: {"usage": empty_usage(), "cost": 0.0})
    model_map: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"usage": empty_usage(), "cost": 0.0}
    )

    for record in records:
        tool = record["tool"]
        model = record["model"]
        usage = record["usage"]
        # Use the source-reported cost when present (e.g. CC Switch logs the real
        # billed amount); otherwise estimate from the local pricing table.
        if record.get("cost") is not None:
            cost = float(record["cost"])
        else:
            cost = estimate_cost(usage, tool, model, pricing)
        day = record["date"]

        daily = daily_map[day]
        daily["date"] = day
        daily["tools"][tool] = daily["tools"].get(tool, 0) + usage["total_tokens"]
        daily["total_tokens"] += usage["total_tokens"]
        daily["cost"] += cost

        add_usage(tool_map[tool]["usage"], usage)
        tool_map[tool]["cost"] += cost

        add_usage(model_map[(tool, model)]["usage"], usage)
        model_map[(tool, model)]["cost"] += cost

    total_tokens = sum(v["usage"]["total_tokens"] for v in tool_map.values())
    total_cost = sum(v["cost"] for v in tool_map.values())
    active_days = len([d for d in daily_map.values() if d["total_tokens"] > 0])

    daily_rows = []
    for day in sorted(daily_map):
        row = daily_map[day]
        tools = {tool: int(row["tools"].get(tool, 0)) for tool in TOOL_COLORS}
        daily_rows.append(
            {
                "date": day,
                "tools": tools,
                "total_tokens": int(row["total_tokens"]),
                "cost": round(float(row["cost"]), 4),
            }
        )

    tool_rows = []
    for tool, item in sorted(
        tool_map.items(), key=lambda kv: kv[1]["usage"]["total_tokens"], reverse=True
    ):
        tokens = item["usage"]["total_tokens"]
        tool_rows.append(
            {
                "tool": tool,
                "tokens": int(tokens),
                "percent": round(tokens / total_tokens * 100, 2) if total_tokens else 0,
                "cost": round(float(item["cost"]), 4),
                "color": TOOL_COLORS.get(tool, "#64748b"),
            }
        )

    model_rows = []
    for (tool, model), item in sorted(
        model_map.items(), key=lambda kv: kv[1]["usage"]["total_tokens"], reverse=True
    ):
        tokens = item["usage"]["total_tokens"]
        model_rows.append(
            {
                "tool": tool,
                "model": model,
                "tokens": int(tokens),
                "percent": round(tokens / total_tokens * 100, 2) if total_tokens else 0,
                "cost": round(float(item["cost"]), 4),
                "color": TOOL_COLORS.get(tool, "#64748b"),
            }
        )

    return {
        "generated_at": dt.datetime.now(_LOCAL_TZ).isoformat(timespec="seconds"),
        "timezone": _TZ_NAME,
        "totals": {
            "tokens": int(total_tokens),
            "cost": round(float(total_cost), 2),
            "active_days": active_days,
        },
        "daily": daily_rows,
        "tools": tool_rows,
        "models": model_rows,
    }


def codex_accounting_revision(snapshot: dict[str, Any]) -> int | None:
    """Revision a persisted snapshot's Codex numbers were computed with.

    ``None`` means there is nothing to recalibrate (no Codex records at all).
    Snapshots written before the field existed report the legacy revision.
    """
    codex = (snapshot.get("sources") or {}).get("Codex") or {}
    try:
        records = int(codex.get("records") or 0)
    except (TypeError, ValueError):
        records = 0
    if records <= 0:
        return None
    revision = codex.get("accounting_revision")
    if isinstance(revision, int):
        return revision
    return LEGACY_CODEX_ACCOUNTING_REVISION


def _codex_collection_is_healthy(meta: dict[str, Any]) -> bool:
    """Only a complete, current-revision Codex read may replace stored history."""
    try:
        records = int(meta.get("records") or 0)
    except (TypeError, ValueError):
        records = 0
    return (
        meta.get("status") == "ok"
        and records > 0
        and meta.get("accounting_revision") == CODEX_ACCOUNTING_REVISION
    )


# Tools whose stored numbers a Codex accounting-revision bump invalidates. Only
# these may come back LOWER on a recalibration run; every other tool keeps the
# high-water mark, because a lower reading there means its logs rotated away, not
# that we corrected anything.
_RECALIBRATED_TOOLS = ("Codex", "Codex via CC Switch")


def _row_cost_share(row: dict[str, Any], tool: str) -> float:
    """That tool's share of a day's cost, prorated by tokens."""
    total = int(row.get("total_tokens", 0) or 0)
    if total <= 0:
        return 0.0
    tokens = int((row.get("tools") or {}).get(tool, 0) or 0)
    return float(row.get("cost", 0.0) or 0.0) * tokens / total


def _merge_recalibrated_row(old_row: dict[str, Any], new_row: dict[str, Any]) -> dict[str, Any]:
    """Per-tool merge for a recalibration run.

    The recalibrated tool takes its freshly computed value in either direction;
    every other tool still keeps whichever reading was larger. A recalibration
    may correct a measurement, never erase one -- so a recalibrated tool that has
    vanished from the fresh read (its logs aged out) also keeps the stored value.
    """
    old_tools = old_row.get("tools") or {}
    new_tools = new_row.get("tools") or {}
    if not old_tools and not new_tools:
        return new_row

    merged_tools: dict[str, int] = {}
    cost = 0.0
    for tool in set(old_tools) | set(new_tools):
        old_value = int(old_tools.get(tool, 0) or 0)
        new_value = int(new_tools.get(tool, 0) or 0)
        if tool in _RECALIBRATED_TOOLS and new_value > 0:
            merged_tools[tool] = new_value
            cost += _row_cost_share(new_row, tool)
        elif new_value >= old_value:
            merged_tools[tool] = new_value
            cost += _row_cost_share(new_row, tool)
        else:
            merged_tools[tool] = old_value
            cost += _row_cost_share(old_row, tool)

    merged = dict(new_row)
    merged["tools"] = merged_tools
    merged["total_tokens"] = sum(merged_tools.values())
    merged["cost"] = round(cost, 4)
    return merged


def _merge_daily_history(
    fresh: dict[str, Any], previous: dict[str, Any], recalibrating: bool = False
) -> dict[str, Any]:
    """High-water-mark merge of per-day aggregates so monotonic stats never shrink.

    Each refresh recomputes the whole snapshot from whatever upstream logs are
    *currently* readable. Those sources rotate, truncate, expire, or clear their
    logs over time (Claude Code / Codex session JSONLs age out; the CC Switch proxy
    DB can drop to zero rows), so a past day's recomputed total can come back LOWER
    than what we recorded before. Token usage for a past day can only have happened;
    it cannot un-happen. So for every date keep whichever snapshot reported the
    larger ``total_tokens`` (today's row legitimately grows as the day goes on, so
    max stays correct for the current day too), then recompute the headline totals
    (cumulative tokens, cost, active_days) from the merged days. Without this, the
    cumulative / active-day / goal-met counters drift DOWN over time as old logs
    disappear. Mutates and returns ``fresh``.

    ``recalibrating`` is the one case where a day may legitimately come back
    lower: the accounting revision changed, so the freshly computed value is the
    correction, not erosion. Even then the relaxation is limited to the tool
    whose accounting changed (see _merge_recalibrated_row) -- the two causes of a
    decrease look identical in the totals, and only one of them is a correction.
    Days the recomputation no longer covers are kept either way, so a
    recalibration never truncates history it did not re-measure.
    """
    prev_daily = {r.get("date"): r for r in (previous.get("daily") or []) if r.get("date")}
    fresh_daily = {r.get("date"): r for r in (fresh.get("daily") or []) if r.get("date")}
    merged: dict[str, dict[str, Any]] = {}
    for date in set(prev_daily) | set(fresh_daily):
        new_row = fresh_daily.get(date)
        old_row = prev_daily.get(date)
        if new_row is None:
            merged[date] = old_row
        elif old_row is None:
            merged[date] = new_row
        elif recalibrating:
            merged[date] = _merge_recalibrated_row(old_row, new_row)
        else:
            new_tok = int(new_row.get("total_tokens", 0))
            old_tok = int(old_row.get("total_tokens", 0))
            # Keep the whole row (tools breakdown + cost) from the larger side so
            # the per-tool figures stay consistent with the chosen total.
            merged[date] = new_row if new_tok >= old_tok else old_row
    daily_rows = [merged[d] for d in sorted(merged)]
    fresh["daily"] = daily_rows
    totals = fresh.setdefault("totals", {})
    totals["tokens"] = sum(int(r.get("total_tokens", 0)) for r in daily_rows)
    totals["cost"] = round(sum(float(r.get("cost", 0.0)) for r in daily_rows), 2)
    totals["active_days"] = len([r for r in daily_rows if int(r.get("total_tokens", 0)) > 0])
    return fresh


# ---------------------------------------------------------------------------
# Daily rhythm (hourly token buckets + pattern classification)
# Ported from macOS 0.1.42 (RhythmAccumulator / DailyRhythm / RhythmTag) so the
# Windows share card can render the "昨日 AI 节奏" view. Pure arithmetic over the
# per-record local timestamps already collected; no new data source.
# ---------------------------------------------------------------------------

RHYTHM_TITLES = {
    "early_starter": "清晨启动型",
    "morning_planner": "上午规划型",
    "afternoon_burst": "下午爆发型",
    "evening_sprint": "晚间冲刺型",
    "night_agent": "夜间 Agent 型",
    "double_peak": "双峰推进型",
    "fragmented": "碎片推进型",
    "one_shot": "一波流型",
    "steady_cruise": "稳定巡航型",
    "quiet_day": "低频轻触型",
}

RHYTHM_SHARE_LINES = {
    "early_starter": "一早就把 AI 拉进工作台",
    "morning_planner": "上午定方向，后面稳稳推进",
    "afternoon_burst": "午后能量拉满，一段时间集中爆发",
    "evening_sprint": "晚间突然加速，把任务向前顶了一截",
    "night_agent": "夜里交给 Agent，把任务往前推",
    "double_peak": "一天两次拉满，节奏很有层次",
    "fragmented": "多时段穿插推进，随手就把活干了",
    "one_shot": "集中一波解决主要战斗",
    "steady_cruise": "稳定巡航，没有明显掉线",
    "quiet_day": "轻量使用，保留一点 AI 手感",
}


def hour_from_iso(ts: str | None) -> int | None:
    parsed = parse_iso(ts)
    return parsed.hour if parsed else None


def _rhythm_threshold(total: int, peak: int) -> int:
    if total <= 0:
        return 1
    return max(1, int(round(max(total * 0.03, peak * 0.30))))


def _rhythm_sum(hourly: list[int], hours) -> int:
    return sum(hourly[h] for h in hours if 0 <= h < len(hourly))


def _rhythm_share(value: int, total: int) -> float:
    return (value / total) if total > 0 else 0.0


def _rhythm_local_peaks(hourly: list[int]) -> list[tuple[int, int]]:
    peaks = []
    for h, tokens in enumerate(hourly):
        if tokens <= 0:
            continue
        prev = hourly[h - 1] if h > 0 else 0
        nxt = hourly[h + 1] if h < len(hourly) - 1 else 0
        if tokens >= prev and tokens >= nxt:
            peaks.append((h, tokens))
    return peaks


def _rhythm_is_double_peak(significant: list[int], peak_tokens: int) -> bool:
    if peak_tokens <= 0:
        return False
    candidates = [p for p in _rhythm_local_peaks(significant) if p[1] >= peak_tokens * 0.45]
    candidates.sort(key=lambda p: p[1], reverse=True)
    candidates = candidates[:5]
    for left in candidates:
        for right in candidates:
            if abs(left[0] - right[0]) >= 4:
                return True
    return False


def _rhythm_classify(
    hourly: list[int],
    significant: list[int],
    total: int,
    peak_hour: int | None,
    peak_tokens: int,
    active_hours: int,
    first_active_hour: int | None,
) -> str:
    if total <= 0:
        return "quiet_day"
    peak_share = _rhythm_share(peak_tokens, total)
    if _rhythm_is_double_peak(significant, peak_tokens):
        return "double_peak"
    if peak_share >= 0.50:
        return "one_shot"

    night_share = _rhythm_share(_rhythm_sum(significant, [21, 22, 23, 0, 1, 2]), total)
    if night_share >= 0.35 or (
        peak_hour is not None and (peak_hour >= 21 or peak_hour <= 2) and night_share >= 0.25
    ):
        return "night_agent"

    evening_share = _rhythm_share(_rhythm_sum(significant, [19, 20]), total)
    if (peak_hour is not None and 19 <= peak_hour <= 20) or evening_share >= 0.30:
        return "evening_sprint"

    afternoon_share = _rhythm_share(_rhythm_sum(significant, range(14, 19)), total)
    if afternoon_share >= 0.35 or (
        peak_hour is not None and 14 <= peak_hour <= 18 and afternoon_share >= 0.25
    ):
        return "afternoon_burst"

    early_share = _rhythm_share(_rhythm_sum(significant, range(5, 10)), total)
    if first_active_hour is not None and first_active_hour <= 8 and early_share >= 0.25:
        return "early_starter"

    morning_share = _rhythm_share(_rhythm_sum(significant, range(8, 13)), total)
    if morning_share >= 0.35 or (
        peak_hour is not None and 8 <= peak_hour <= 12 and morning_share >= 0.25
    ):
        return "morning_planner"

    if active_hours >= 6 and peak_share < 0.35:
        return "fragmented"
    if active_hours >= 4:
        return "steady_cruise"
    return "quiet_day"


def compute_daily_rhythm(date: str, hourly: list[int]) -> dict[str, Any]:
    """Build a DailyRhythm-equivalent dict from a 24-slot hourly token list."""
    hourly = [int(t) for t in hourly]
    total = sum(hourly)
    peak_tokens = max(hourly) if hourly else 0
    # Earliest hour holding the max (matches Swift max(by:) tie-break -> lowest offset).
    peak_hour = hourly.index(peak_tokens) if peak_tokens > 0 else None
    threshold = _rhythm_threshold(total, peak_tokens)
    significant = [t if t >= threshold else 0 for t in hourly]
    active_hours = sum(1 for t in significant if t > 0)
    first_active = next((h for h, t in enumerate(significant) if t > 0), None)
    last_active = next((h for h in range(len(significant) - 1, -1, -1) if significant[h] > 0), None)
    primary = _rhythm_classify(
        hourly, significant, total, peak_hour, peak_tokens, active_hours, first_active
    )
    # Displayed 夜间占比 uses RAW buckets 21-23 + 0-2 (matches ShareRhythmCardView.nightShare,
    # which differs from the classifier's significant-bucket night window).
    night_tokens = _rhythm_sum(hourly, [21, 22, 23]) + _rhythm_sum(hourly, [0, 1, 2])
    night_share = _rhythm_share(night_tokens, total)
    # Longest run of consecutive significant hours (matches view longestActiveStreak).
    best = cur = 0
    for t in significant:
        if t > 0:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    longest_streak = max(best, 1 if active_hours > 0 else 0)
    return {
        "date": date,
        "buckets": hourly,
        "total_tokens": total,
        "peak_hour": peak_hour,
        "peak_tokens": peak_tokens,
        "active_hours": active_hours,
        "first_active_hour": first_active,
        "last_active_hour": last_active,
        "primary_tag": primary,
        "title": RHYTHM_TITLES[primary],
        "share_line": RHYTHM_SHARE_LINES[primary],
        "night_share": night_share,
        "longest_streak": longest_streak,
    }


def compute_rhythms(records: list[dict[str, Any]], keep_days: int = 14) -> list[dict[str, Any]]:
    """Per-date hourly rhythms from collected records (keeps the most recent N days)."""
    by_date: dict[str, list[int]] = {}
    for record in records:
        hour = hour_from_iso(record.get("timestamp"))
        if hour is None or not (0 <= hour < 24):
            continue
        date = record.get("date")
        if not date:
            continue
        tokens = int(record.get("usage", {}).get("total_tokens", 0) or 0)
        if tokens <= 0:
            continue
        by_date.setdefault(date, [0] * 24)[hour] += tokens
    rhythms = [compute_daily_rhythm(d, by_date[d]) for d in sorted(by_date)]
    if keep_days:
        rhythms = rhythms[-keep_days:]
    return rhythms


def rhythm_for(snapshot: dict[str, Any], date: str) -> dict[str, Any] | None:
    for r in snapshot.get("rhythms") or []:
        if r.get("date") == date:
            return r
    return None


def yesterday_rhythm(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Yesterday's rhythm, or an empty quiet-day rhythm so the card still renders."""
    key = (dt.datetime.now(_LOCAL_TZ).date() - dt.timedelta(days=1)).isoformat()
    found = rhythm_for(snapshot, key)
    return found if found else compute_daily_rhythm(key, [0] * 24)


# ---------------------------------------------------------------------------
# Collection checkpoint (macOS 0.1.48 energy work)
#
# Re-reading every log costs seconds; asking the filesystem whether any log
# changed costs milliseconds. A checkpoint records what the inputs looked like
# when a collection last ran, so an unattended refresh that would produce a
# byte-identical snapshot can be skipped outright.
# ---------------------------------------------------------------------------

COLLECTION_STATE_SCHEMA_VERSION = 1

# How long a checkpoint may vouch for the inputs before a full, fingerprint-
# validated collection is required regardless. Bounds the damage of any
# stat-based blind spot to a day.
COLLECTION_CHECKPOINT_TTL_SECONDS = 24 * 60 * 60

COLLECTION_UPDATED = "updated"
COLLECTION_UNCHANGED = "unchanged"
COLLECTION_UPDATED_SOURCE_CHANGED = "updated_source_changed"


def _now_timestamp() -> float:
    return dt.datetime.now(_LOCAL_TZ).timestamp()


def _include_agent_host(settings: dict[str, Any] | None) -> bool:
    return bool((settings or {}).get("include_agent_host_estimates", True))


def _include_workbuddy(settings: dict[str, Any] | None) -> bool:
    return bool((settings or {}).get("include_workbuddy", True))


def _source_file_states(
    include_agent_host: bool = True, include_workbuddy: bool = True
) -> list[list[Any]]:
    candidates = codex_session_paths() + claude_code_session_paths()
    if include_workbuddy:
        candidates += workbuddy.session_paths()
    if include_agent_host:
        candidates += agent_host.source_file_paths()
    db = _cc_switch_db_path()
    if db:
        candidates.append(str(db))
    # Pricing feeds every cost in the snapshot and the file is user-editable, so
    # a hand-edited rate has to invalidate the checkpoint exactly like a new log
    # line does -- otherwise the edit sits there looking inert (LL-007).
    candidates.append(str(paths.PRICING_JSON))

    states: list[list[Any]] = []
    for path in sorted(set(candidates)):
        meta = _file_meta(path)
        if meta:
            states.append([path, meta[0], meta[1]])
    return states


def collection_state(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """A stat-only description of every input a collection depends on.

    Comparing two of these answers "would collecting again change anything?" for
    the price of one stat per log file. Mirrors macOS UsageCollectionState; the
    settings fields are the ones that change which records survive collection.
    """
    conf = settings or {}
    try:
        history_days = int(conf.get("history_days", 180) or 180)
    except (TypeError, ValueError):
        history_days = 180
    return {
        "schema_version": COLLECTION_STATE_SCHEMA_VERSION,
        "history_days": history_days,
        "retain_all_history": bool(conf.get("retain_all_history")),
        "include_agent_host_estimates": _include_agent_host(conf),
        "include_workbuddy": _include_workbuddy(conf),
        "timezone": _TZ_NAME,
        # A day rollover closes yesterday's row and opens today's, so it must
        # invalidate the checkpoint even when not a single log line moved.
        "window_day": dt.datetime.now(_LOCAL_TZ).date().isoformat(),
        "files": _source_file_states(_include_agent_host(conf), _include_workbuddy(conf)),
    }


def load_collection_checkpoint() -> dict[str, Any] | None:
    try:
        with paths.COLLECTION_CHECKPOINT_JSON.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("state"), dict):
        return None
    try:
        float(data["verified_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if data["state"].get("schema_version") != COLLECTION_STATE_SCHEMA_VERSION:
        return None
    return data


def save_collection_checkpoint(state: dict[str, Any], now: float | None = None) -> None:
    try:
        paths.ensure_dirs()
        payload = {
            "verified_at": float(now if now is not None else _now_timestamp()),
            "state": state,
        }
        tmp = paths.COLLECTION_CHECKPOINT_JSON.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        tmp.replace(paths.COLLECTION_CHECKPOINT_JSON)
    except Exception:
        pass  # A missing checkpoint only ever costs one more full collection.


def checkpoint_is_fresh(checkpoint: dict[str, Any] | None, now: float) -> bool:
    if not checkpoint:
        return False
    try:
        verified_at = float(checkpoint.get("verified_at", 0.0))
    except (TypeError, ValueError):
        return False
    return (now - verified_at) < COLLECTION_CHECKPOINT_TTL_SECONDS


def should_skip_collection(
    *,
    force: bool,
    has_snapshot: bool,
    checkpoint: dict[str, Any] | None,
    state: dict[str, Any],
    now: float,
) -> bool:
    """Skip only with a snapshot already on disk and a recent checkpoint agreeing
    that the inputs are exactly where that snapshot left them."""
    if force or not has_snapshot or not checkpoint:
        return False
    if not checkpoint_is_fresh(checkpoint, now):
        return False
    return checkpoint.get("state") == state


def checkpoint_should_persist(
    before: dict[str, Any], after: dict[str, Any]
) -> bool:
    """Only vouch for inputs that held still for the whole collection.

    A log appended to mid-run was read in a state we can no longer describe, so
    recording it would let the next refresh skip work it still owes.
    """
    return before == after


def collect_all(
    settings: dict[str, Any] | None = None, *, force_full_validation: bool = True
) -> dict[str, Any]:
    if settings:
        configure_timezone(settings.get("timezone"))
    history_days = int((settings or {}).get("history_days", 180) or 180)
    # When the user opts to retain all history, scan every log (no cutoff) so
    # cumulative totals stay all-time; otherwise skip logs older than the window.
    if (settings or {}).get("retain_all_history"):
        cutoff = None
    else:
        cutoff = source_file_cutoff(history_days)
    pricing = load_pricing()
    cache, stale_cache_revision = load_cache_state()
    live_paths: set[str] = set()
    codex_records, codex_meta = collect_codex(
        cache, live_paths, modified_since=cutoff, full_validation=force_full_validation
    )
    claude_records, claude_meta = collect_claude_code(
        cache, live_paths, modified_since=cutoff, full_validation=force_full_validation
    )
    cc_switch_records, cc_switch_meta = collect_cc_switch_proxy()
    # Drop cache entries for files no longer scanned (deleted or aged past the
    # history window) — matches the macOS collector's livePaths pruning.
    cache["files"] = {p: e for p, e in cache["files"].items() if p in live_paths}
    save_cache(cache)
    # Drop CC Switch proxy rows that duplicate native log records (the same
    # request routed through the proxy is logged twice) before aggregating.
    dedup = deduplicate_cross_source(
        codex_records + claude_records, cc_switch_records
    )
    cc_switch_meta = _annotate_cc_switch_meta(cc_switch_meta, dedup)
    all_records = list(dedup["records"])
    workbuddy_meta: dict[str, Any] = {"status": "disabled"}
    if _include_workbuddy(settings):
        # Real WorkBuddy usage. Kept out of cross-source dedup: it is its own
        # app with its own log, so no proxy row can duplicate it.
        try:
            workbuddy_records, workbuddy_meta = collect_workbuddy(
                cache, live_paths, modified_since=cutoff, full_validation=force_full_validation
            )
            all_records.extend(workbuddy_records)
        except Exception:
            workbuddy_meta = {"status": "error"}
    agent_host_meta: dict[str, Any] = {"status": "disabled", "estimated": True}
    if _include_agent_host(settings):
        # Estimated Cursor / Grok Build usage. Kept out of cross-source dedup: it
        # reads a different store than any native log, so nothing can overlap.
        try:
            agent_records, agent_host_meta = agent_host.collect(
                _LOCAL_TZ, modified_since=cutoff
            )
            for record in agent_records:
                record["model"] = model_key(record.get("model"))
            all_records.extend(agent_records)
        except Exception:
            agent_host_meta = {"status": "error", "estimated": True}
    result = aggregate(all_records, pricing)
    result["rhythms"] = compute_rhythms(all_records)
    # Preserve historical per-day aggregates. A pure recompute-from-current-logs
    # makes cumulative / active-day / goal-met counts shrink as upstream logs
    # rotate or expire (e.g. the CC Switch proxy DB dropping to zero rows). Merge
    # against the last persisted snapshot, high-water-mark per day, so those stats
    # stay monotonic. Best-effort: never let a read/merge error break collection.
    #
    # The exception is a Codex accounting revision bump: the stored numbers were
    # produced by a method we have since corrected, so on that one run the fresh
    # values must be allowed to replace them (in both directions). Guarded on the
    # new read being healthy -- a degraded scan must not be mistaken for a
    # correction (mirrors macOS validateRecalibrationCandidate).
    try:
        previous = load_snapshot_safe()
        previous_revision = codex_accounting_revision(previous)
        if previous_revision is None and stale_cache_revision is not None:
            previous_revision = stale_cache_revision
        recalibrating = (
            previous_revision is not None
            and previous_revision < CODEX_ACCOUNTING_REVISION
            and _codex_collection_is_healthy(codex_meta)
        )
        if recalibrating:
            codex_meta["recalibrated_from_revision"] = previous_revision
        _merge_daily_history(result, previous, recalibrating=recalibrating)
    except Exception:
        pass
    result["sources"] = {
        "Codex": codex_meta,
        "Claude Code": claude_meta,
        "CC Switch Proxy": cc_switch_meta,
        "WorkBuddy": workbuddy_meta,
        "Cursor / Grok Build (estimated)": agent_host_meta,
    }
    return result


# ---------------------------------------------------------------------------
# Output / IO helpers
# ---------------------------------------------------------------------------


def _dashboard_phrase(progress: float) -> str:
    if progress >= 1:
        return "今天已经走满"
    if progress >= 0.65:
        return "快到一个亿了"
    if progress >= 0.3:
        return "节奏不错"
    return "刚开始热身"


def build_dashboard_view(data: dict[str, Any], settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Derive the 'Today' hero metrics for the dashboard (mirrors macOS TodayView).

    The daily goal is a setting, not part of the usage snapshot, so it is injected
    here along with today's progress and the goal-met day count.
    """
    goal = 100_000_000
    if settings:
        try:
            goal = max(1, int(settings.get("daily_goal_tokens", goal)))
        except Exception:
            goal = 100_000_000
    today = today_row(data)
    today_tokens = int(today.get("total_tokens", 0))
    progress = (today_tokens / goal) if goal > 0 else 0.0
    totals = data.get("totals", {}) or {}
    return {
        "goal": goal,
        "today_tokens": today_tokens,
        "today_cost": float(today.get("cost", 0.0)),
        "today_date": today.get("date", ""),
        "progress": progress,
        "percent": min(progress * 100, 999),
        "phrase": _dashboard_phrase(progress),
        "cumulative": int(totals.get("tokens", 0)),
        "active_days": int(totals.get("active_days", 0)),
        "goal_days": goal_days(data, goal),
        "month_average": month_average(data),
    }


def write_outputs(data: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
    paths.ensure_dirs()
    tmp_json = paths.DATA_JSON.with_suffix(".json.tmp")
    tmp_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_json.replace(paths.DATA_JSON)
    write_dashboard(data, settings)


def write_dashboard(data: dict[str, Any], settings: dict[str, Any] | None = None) -> None:
    """Render only the HTML (also used after importing another computer's data)."""
    from . import dashboard  # local import to avoid a cycle

    paths.ensure_dirs()
    view = build_dashboard_view(data, settings)
    try:
        stats = devices.statistics(data, view["goal"])
    except Exception as exc:  # the dashboard must render without the statistics
        log_error(exc)
        stats = None
    tmp_html = paths.DASHBOARD_HTML.with_suffix(".html.tmp")
    tmp_html.write_text(dashboard.render_dashboard(data, view, stats), encoding="utf-8")
    tmp_html.replace(paths.DASHBOARD_HTML)


def run_collection(
    settings: dict[str, Any] | None = None, *, force: bool = False
) -> tuple[dict[str, Any], str]:
    """Collect and persist, skipping the work when no input has changed.

    This is what the tray and the CLI call; ``collect_all`` stays the pure
    "read everything right now" function. Returns the snapshot plus one of
    COLLECTION_UNCHANGED / COLLECTION_UPDATED / COLLECTION_UPDATED_SOURCE_CHANGED
    so callers can tell a skipped refresh from a real one.

    Mirrors macOS DataService.runCollector.
    """
    if settings:
        configure_timezone(settings.get("timezone"))
    now = _now_timestamp()
    state_before = collection_state(settings)
    checkpoint = load_collection_checkpoint()
    was_fresh = checkpoint_is_fresh(checkpoint, now)
    if should_skip_collection(
        force=force,
        has_snapshot=paths.DATA_JSON.exists(),
        checkpoint=checkpoint,
        state=state_before,
        now=now,
    ):
        return load_snapshot_safe(), COLLECTION_UNCHANGED

    # Trust size+mtime only while a fresh checkpoint is vouching for the inputs;
    # otherwise pay for the content fingerprints (the expensive, thorough check).
    data = collect_all(settings, force_full_validation=force or not was_fresh)
    write_outputs(data, settings)

    state_after = collection_state(settings)
    if checkpoint_should_persist(state_before, state_after):
        save_collection_checkpoint(state_after, now=_now_timestamp())
        return data, COLLECTION_UPDATED
    return data, COLLECTION_UPDATED_SOURCE_CHANGED


def snapshot_generated_at(snapshot: dict[str, Any]) -> dt.datetime | None:
    """Parse a snapshot's generated_at, or None if it is missing/unreadable."""
    raw = (snapshot or {}).get("generated_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_LOCAL_TZ)


def load_snapshot_safe() -> dict[str, Any]:
    try:
        with paths.DATA_JSON.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {
            "generated_at": None,
            "timezone": _TZ_NAME,
            "totals": {"tokens": 0, "cost": 0.0, "active_days": 0},
            "daily": [],
            "tools": [],
            "models": [],
            "rhythms": [],
            "sources": {},
        }


def today_row(snapshot: dict[str, Any]) -> dict[str, Any]:
    key = dt.datetime.now(_LOCAL_TZ).date().isoformat()
    daily = snapshot.get("daily") or []
    for row in reversed(daily):
        if row.get("date") == key:
            return row
    if daily:
        return daily[-1]
    return {"date": key, "tools": {}, "total_tokens": 0, "cost": 0.0}


def month_average(snapshot: dict[str, Any]) -> int:
    rows = (snapshot.get("daily") or [])[-30:]
    if not rows:
        return 0
    return sum(int(r.get("total_tokens", 0)) for r in rows) // len(rows)


def goal_days(snapshot: dict[str, Any], goal: int) -> int:
    return len([r for r in (snapshot.get("daily") or []) if int(r.get("total_tokens", 0)) >= goal])


def human_tokens(tokens: int | float) -> str:
    value = float(tokens or 0)
    if value >= 100_000_000:
        return f"{value / 100_000_000:.2f}亿"
    if value >= 10_000:
        return f"{value / 10_000:.1f}万"
    return f"{value:.0f}"


def log_error(exc: BaseException) -> None:
    try:
        paths.ensure_dirs()
        with paths.ERROR_LOG.open("a", encoding="utf-8") as f:
            stamp = dt.datetime.now(_LOCAL_TZ).isoformat(timespec="seconds")
            f.write(f"[{stamp}] {exc!r}\n{traceback.format_exc()}\n")
    except Exception:
        pass
