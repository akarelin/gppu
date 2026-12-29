"""Shared SessionManager Session Registry primitives (zero optional dependencies).

Consolidates canonical session identity normalization, multi-store provenance merging,
time validation, path-derived cwd/host extraction, and multi-copy transcript comparison
for Linked Data 0.4.1 (`sessions.sessions` 0x2001).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SESSION_TIME_FLOOR = datetime(2023, 1, 1, tzinfo=UTC)
SESSION_TIME_FUTURE_TOLERANCE = timedelta(days=1)
NAME_LIMIT = 200
LEGACY_TRUNCATION_LENGTHS: frozenset[int] = frozenset({90, 120, 180, 200, 254})
_TRAILING_DANGLING_PUNCT = " \t,;:–—-([{"
_TERMINAL_END_CHARS = ".!?:…)]}\"'”»`"
REPRO_RECORD_TYPE = "session-repro"

_FLAG_DELETED = 4
_FLAG_HIDDEN = 8
_FLAG_ARCHIVED = 16
_FLAG_STATUS_MASK = _FLAG_DELETED | _FLAG_HIDDEN | _FLAG_ARCHIVED

RETIRED_OR_ARCHIVED_CONFLICT_SQL = (
    "("
    "lower(left(ltrim(coalesce(sessions.sessions.meta->>'display_name', '')), 9)) = '[retired ' "
    "OR lower(left(ltrim(coalesce(sessions.sessions.data->>'title', '')), 9)) = '[retired ' "
    "OR lower(left(ltrim(coalesce(EXCLUDED.meta->>'display_name', '')), 9)) = '[retired ' "
    "OR lower(left(ltrim(coalesce(EXCLUDED.data->>'title', '')), 9)) = '[retired ' "
    "OR coalesce(sessions.sessions.status, '') = 'archived' "
    "OR (coalesce(sessions.sessions.flags, 0) & 16) <> 0 "
    "OR coalesce(EXCLUDED.status, '') = 'archived' "
    "OR (coalesce(EXCLUDED.flags, 0) & 16) <> 0 "
    "OR lower(coalesce(EXCLUDED.data->>'state', '')) = 'archived'"
    ")"
)
CONFLICT_STATUS_SQL = (
    f"CASE WHEN {RETIRED_OR_ARCHIVED_CONFLICT_SQL} THEN 'archived' ELSE EXCLUDED.status END"
)
CONFLICT_FLAGS_SQL = (
    f"CASE WHEN {RETIRED_OR_ARCHIVED_CONFLICT_SQL} "
    "THEN ((coalesce(sessions.sessions.flags, 0)::int & ~28) | 16)::smallint "
    "ELSE sessions.sessions.flags END"
)
CONFLICT_DATA_ARCHIVE_SUFFIX_SQL = (
    f"CASE WHEN {RETIRED_OR_ARCHIVED_CONFLICT_SQL} "
    "THEN '{\"state\": \"archived\", \"live_streaming\": false}'::jsonb "
    "ELSE '{}'::jsonb END"
)
CONFLICT_META_SQL = (
    "CASE WHEN lower(left(ltrim(coalesce(sessions.sessions.meta->>'display_name', '')), 9)) = '[retired ' "
    "AND lower(left(ltrim(coalesce(EXCLUDED.meta->>'display_name', '')), 9)) <> '[retired ' "
    "THEN EXCLUDED.meta || jsonb_build_object('display_name', sessions.sessions.meta->>'display_name') "
    "ELSE EXCLUDED.meta END"
)


def is_retired_session_title(*titles: Any) -> bool:
    """Return True if any candidate session title starts with `'[Retired '` (case-insensitive)."""
    for raw in titles:
        if raw and str(raw).lstrip().lower().startswith("[retired "):
            return True
    return False


def enforce_retired_session_fields(
    status: str | None,
    flags: int | None,
    data: dict[str, Any],
    meta: dict[str, Any],
    *,
    extra_titles: tuple[Any, ...] = (),
    old_status: str | None = None,
    old_flags: int | None = None,
) -> tuple[str, int]:
    """Force `status='archived'`, `flags |= 16`, and `data.state='archived'` for any retired/archived session."""
    eff_status = str(status or "active").strip().lower() or "active"
    eff_flags = int(flags or 0)
    if eff_status in ("deleted", "rejected") or (eff_flags & _FLAG_DELETED) != 0:
        return eff_status, eff_flags
    old_st = str(old_status or "").strip().lower()
    old_fl = int(old_flags or 0)
    retired_title = is_retired_session_title(
        meta.get("display_name"),
        data.get("title"),
        *extra_titles,
    )
    already_archived = (
        eff_status == "archived"
        or (eff_flags & _FLAG_ARCHIVED) != 0
        or old_st == "archived"
        or (old_fl & _FLAG_ARCHIVED) != 0
        or str(data.get("state") or "").strip().lower() == "archived"
    )
    if retired_title or already_archived:
        eff_status = "archived"
        eff_flags = (eff_flags & ~_FLAG_STATUS_MASK) | _FLAG_ARCHIVED
        data["state"] = "archived"
        data["live_streaming"] = False
    return eff_status, eff_flags

_AGENT_COMPOSITE_RE = re.compile(
    r"^(?P<parent>[0-9a-fA-F-]{36})(?:#agent-|__subagent-)(?P<agent>.+)$"
)
_BARE_AGENT_RE = re.compile(r"^agent-(?P<agent>.+)$", re.I)
_UID_PREFIX_RE = re.compile(r"^(?:cc|cx|mcp)-", re.I)
_CWD_SLUG_RE = re.compile(r"^(?:[A-Za-z]--|-(?:home|Users)-)")
_WIN_CWD_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|[A-Za-z]--)")
ARCHIVE_HOSTS: frozenset[str] = frozenset({"s1", "s2", "s9"})
WINDOWS_HOSTS: frozenset[str] = frozenset({"alex-pc", "alex-laptop"})
MACOS_HOSTS: frozenset[str] = frozenset({"alex-mac"})
LINUX_HOSTS: frozenset[str] = frozenset({"trix", "five", "seven", "iot", "kolme"})
INVALID_HOST_TOKENS: frozenset[str] = frozenset(
    {
        "",
        "?",
        "-",
        "--",
        "unknown",
        "none",
        "null",
        "n/a",
        "na",
        "nil",
        "unset",
        "undefined",
        "localhost",
        "127.0.0.1",
        "::1",
        "codex",
        "claude-code",
        "claude_code",
    }
)
_LIVE_HOST_STORES: frozenset[str] = frozenset({"hook", "live_session_watcher", "agy_bridge", "admin_ui", "api"})
_HARNESS_HOST_SEG_RE = re.compile(
    r"^(?:Codex|Claude Code|Claude|Hermes|OpenClaw|Langfuse)[ _-]+(?P<host>[A-Za-z][A-Za-z0-9-]*)$"
)
_DATED_HOST_SEG_RE = re.compile(
    r"^(?P<yymmdd>\d{6})[ _-]+(?P<host>[A-Za-z][A-Za-z0-9-]*)$"
)
_UUID_LIKE_HOST_RE = re.compile(
    r"^(?:[0-9a-f]{8}-)?[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.I,
)
_ARCHIVE_SUFFIX_RE = re.compile(r"(?:\.tar\.(?:gz|bz2|xz|zst)|\.(?:zip|rar|7z|tar|tgz|tbz2|txz))$", re.I)
_LOG_FILE_SUFFIX_RE = re.compile(r"\.(?:jsonl|json|db|sqlite|sqlite3|log|txt|md|csv|tsv|yaml|yml|toml|py)$", re.I)
_PROJECT_ANCESTORS = frozenset({"projects", "dev", "work"})
_NON_HOST_TOKENS = frozenset(
    {
        "agent",
        "agents",
        "agy",
        "ai",
        "antigravity",
        "api",
        "app",
        "archive",
        "archives",
        "backup",
        "backups",
        "batch",
        "bot",
        "cache",
        "chatgpt",
        "claude",
        "cli",
        "cline",
        "cloud",
        "code",
        "codex",
        "config",
        "configs",
        "contacts",
        "copilot",
        "copy",
        "crap",
        "cursor",
        "d26",
        "data",
        "deepseek",
        "desktop",
        "dev",
        "docs",
        "draft",
        "export",
        "exports",
        "game",
        "gemini",
        "genspark",
        "gppu",
        "grok",
        "hermes",
        "history",
        "home",
        "inbox",
        "kimi",
        "kit",
        "llm",
        "llms",
        "local",
        "log",
        "logs",
        "manus",
        "max",
        "mcp",
        "mirror",
        "monica",
        "notes",
        "openai",
        "openclaw",
        "opencode",
        "openviking",
        "outbox",
        "perplexity",
        "plans",
        "poe",
        "pro",
        "project",
        "projects",
        "ran",
        "raw",
        "session",
        "sessions",
        "studio",
        "suno",
        "sync",
        "temp",
        "test",
        "tests",
        "tmp",
        "transcripts",
        "ui",
        "user",
        "users",
        "web",
        "windsurf",
        "work",
    }
)


def _is_non_host_candidate(candidate: str, *, is_dated: bool) -> bool:
    """Reject tool/archive/project words like `Code`, `sessions`, `suno-batch`, `Game-Studio` when unconfirmed."""
    low = candidate.lower()
    if low in _NON_HOST_TOKENS:
        return True
    parts = [p for p in low.split("-") if p]
    if not parts:
        return True
    if is_dated:
        if len(parts) > 2:
            return True
        if any(p in _NON_HOST_TOKENS for p in parts):
            return True
        return False
    return all(p in _NON_HOST_TOKENS for p in parts)

HARNESS_ALIASES: dict[str, str] = {
    "cc": "cc",
    "claude": "cc",
    "claude-code": "cc",
    "claude_code": "cc",
    "claude-code-subagent": "cc",
    "claude_ai": "claude_ai",
    "claude.ai": "claude_ai",
    "claude-ai": "claude_ai",
    "cx": "cx",
    "codex": "cx",
    "agy": "agy",
    "antigravity": "agy",
    "gemini": "gemini",
    "hermes": "hermes",
    "hs": "hermes",
    "openclaw": "openclaw",
    "openviking": "openviking",
    "ov-bot": "openviking",
    "mcp-store": "openviking",
    "copilot": "copilot",
    "chatgpt": "chatgpt",
    "manus": "manus",
    "genspark": "genspark",
    "monica": "monica",
    "butterflyeffect": "monica",
    "grok": "grok",
    "perplexity": "perplexity",
    "cursor": "cursor",
    "windsurf": "windsurf",
    "cline": "cline",
    "opencode": "opencode",
    "deepseek": "deepseek",
    "kimi": "kimi",
    "poe": "poe",
}

STORE_TRUST_ORDER: tuple[str, ...] = (
    "sd_agents",
    "lake_timeseries",
    "fileindexer",
    "lake_exports",
    "archive_backfill",
    "hook",
    "api",
    "five_ld",
    "prior_ld",
    "chatgpt",
    "claude_ai",
    "files",
    "fs",
    "index",
    "agent/session-manager",
    "timeline",
    "textlake",
    "sessioner",
    "everything",
    "openviking",
    "openviking mirror",
)

_STORE_RANK: dict[str, int] = {name: idx for idx, name in enumerate(STORE_TRUST_ORDER)}


def strip_nul(obj: Any) -> Any:
    """Recursively strip NUL bytes from strings so JSONB serialization never fails on \\u0000."""
    if isinstance(obj, str):
        return obj.replace("\x00", "")
    if isinstance(obj, list):
        return [strip_nul(v) for v in obj]
    if isinstance(obj, tuple):
        return [strip_nul(v) for v in obj]
    if isinstance(obj, dict):
        return {
            (k.replace("\x00", "") if isinstance(k, str) else k): strip_nul(v)
            for k, v in obj.items()
        }
    return obj


def clip_word_boundary(
    text: str | None,
    max_len: int,
    *,
    ellipsis: str = "…",
) -> str:
    """Clip `text` cleanly to at most `max_len` characters on a word boundary with `ellipsis`.

    Never cuts inside a word unless a single whitespace-free token exceeds `max_len`
    (in which case it prefers breaking on a path/identifier delimiter when available).
    """
    if not text or max_len <= 0:
        return ""
    s = str(text).replace("\x00", "").strip()
    if not s or len(s) <= max_len:
        return s
    if max_len <= len(ellipsis):
        return s[:max_len]
    budget = max_len - len(ellipsis)
    if s[budget].isspace():
        cut = s[:budget].rstrip(_TRAILING_DANGLING_PUNCT)
        if cut:
            return cut + ellipsis
    prefix = s[:budget]
    last_ws = -1
    for m in re.finditer(r"\s+", prefix):
        last_ws = m.start()
    if last_ws > 0:
        cut = prefix[:last_ws].rstrip(_TRAILING_DANGLING_PUNCT)
        if cut:
            return cut + ellipsis
    # Single giant token (URL, path, identifier): prefer a natural delimiter in the second half.
    min_sep = max(1, budget // 2)
    for sep in ("/", "\\", "-", "_", "."):
        sep_idx = prefix.rfind(sep, min_sep)
        if sep_idx >= min_sep:
            cut = prefix[:sep_idx].rstrip(_TRAILING_DANGLING_PUNCT)
            if cut:
                return cut + ellipsis
    return prefix.rstrip() + ellipsis


def repair_truncated_title(
    raw: str | None,
    *,
    longer_source: str | None = None,
    legacy_lengths: frozenset[int] = LEGACY_TRUNCATION_LENGTHS,
    ellipsis: str = "…",
) -> str:
    """Repair a legacy blindly-sliced session title/topic (e.g. `[:90]` / `[:120]` / `[:200]`) at word boundary.

    - Leaves complete titles, human-edited titles, and strings already ending with `…`/`...` untouched.
    - When `longer_source` strictly extends `raw`, detects exact mid-word cuts (and near-limit word cuts)
      and repairs back to a clean word boundary with `…`.
    - When no longer source is available, repairs strings sitting at exact legacy blind-slice lengths
      (`90`, `120`, `180`, `200`, `254`) that end mid-word without terminal punctuation.
    """
    if not raw:
        return ""
    raw_str = str(raw).replace("\x00", "")
    s = raw_str.strip()
    if not s or s.endswith(ellipsis) or s.endswith("..."):
        return s

    ref = str(longer_source or "").replace("\x00", "").strip()
    if ref and len(ref) > len(s) and ref.startswith(s):
        next_ch = ref[len(s)]
        if s[-1] in ".!?" and next_ch.isspace():
            return s
        near_legacy = (
            len(s) >= 60
            or len(s) in legacy_lengths
            or len(raw_str) in legacy_lengths
            or (len(s) + 1) in legacy_lengths
        )
        if near_legacy:
            if next_ch.isalnum():
                last_ws = -1
                for m in re.finditer(r"\s+", s):
                    last_ws = m.start()
                if last_ws > 0:
                    cut = s[:last_ws].rstrip(_TRAILING_DANGLING_PUNCT)
                    if cut:
                        return cut + ellipsis
            cut = s.rstrip(_TRAILING_DANGLING_PUNCT)
            if cut:
                return cut + ellipsis

    if len(raw_str) in legacy_lengths and raw_str[-1].isspace():
        if s[-1] not in ".!?":
            cut = s.rstrip(_TRAILING_DANGLING_PUNCT)
            if cut:
                return cut + ellipsis
        return s

    if len(s) in legacy_lengths and s[-1] not in _TERMINAL_END_CHARS:
        if s[-1].isalnum() or s[-1] in "-'":
            last_ws = -1
            for m in re.finditer(r"\s+", s):
                last_ws = m.start()
            if last_ws > 0:
                cut = s[:last_ws].rstrip(_TRAILING_DANGLING_PUNCT)
                if cut:
                    return cut + ellipsis
        cut = s.rstrip(_TRAILING_DANGLING_PUNCT)
        if cut:
            return cut + ellipsis

    return s


def merge_file_entry_preserving_read_at(
    prev_entry: Mapping[str, Any] | None,
    new_entry: Mapping[str, Any],
    *,
    clear_gone_at: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Merge a `meta.files[key]` copy descriptor without churning `read_at` when semantic fields are unchanged."""
    clean_new = {k: v for k, v in new_entry.items() if v is not None}
    if prev_entry is None:
        merged = dict(clean_new)
        if clear_gone_at:
            merged.pop("gone_at", None)
        return merged, True
    merged = {**prev_entry, **clean_new}
    if clear_gone_at:
        merged.pop("gone_at", None)
    prev_cmp = {k: v for k, v in prev_entry.items() if k != "read_at"}
    merged_cmp = {k: v for k, v in merged.items() if k != "read_at"}
    if merged_cmp == prev_cmp:
        return dict(prev_entry), False
    return merged, True


def first_line(text: str | None, limit: int = NAME_LIMIT) -> str:
    """First non-empty line of text, NUL-free and clipped cleanly on a word boundary to `limit`."""
    if not text:
        return ""
    for line in str(text).replace("\x00", "").splitlines():
        stripped = line.strip()
        if stripped:
            return clip_word_boundary(stripped, limit)
    return ""


def normalize_harness(raw: str | None) -> str | None:
    """Normalize legacy and short harness spellings to canonical LD 0.4.1 slugs."""
    if raw is None:
        return None
    cleaned = str(raw).strip().lower()
    if not cleaned:
        return None
    if cleaned in HARNESS_ALIASES:
        return HARNESS_ALIASES[cleaned]
    return re.sub(r"[^0-9a-z_-]+", "_", cleaned).strip("_-") or None


def normalize_host(raw: Any) -> str | None:
    """Normalize a session host string to canonical lowercase short hostname.

    - Lowercases and trims whitespace and trailing dots.
    - Strips `.local`, `.karel.in`, and other FQDN domain suffixes while preserving `.wsl`
      (e.g. `Alex-PC` -> `alex-pc`, `s1.karel.in` -> `s1`, `Alex-PC.WSL` -> `alex-pc.wsl`).
    - Rejects sentinel / placeholder / non-host values (`''`, `'?'`, `'unknown'`, `'-'`, `'none'`, `'localhost'`, etc.).
    """
    if raw is None:
        return None
    s = str(raw).strip().lower().rstrip(".")
    if not s or s in INVALID_HOST_TOKENS:
        return None
    if s.endswith(".local"):
        s = s[: -len(".local")].rstrip(".")
    elif s.endswith(".karel.in"):
        s = s[: -len(".karel.in")].rstrip(".")
    elif "." in s and not s.endswith(".wsl"):
        s = s.split(".", 1)[0].rstrip(".")
    if not s or s in INVALID_HOST_TOKENS:
        return None
    return s


def resolve_session_host(
    hosts: Iterable[Any],
    *,
    cwd: str | None = None,
    written_on: str | None = None,
    host_recency: Mapping[str, tuple[int, datetime | None]] | None = None,
) -> str | None:
    """Resolve the canonical primary host from observed hosts, path-origin, cwd, and active recency.

    - Filters out NAS/archive storage hosts (`s1`, `s2`, `s9`) whenever any compute host exists.
    - Disambiguates multiple compute hosts using `cwd` (Windows drive/slug, macOS `/Users/`, Linux `/home/`).
    - Breaks remaining ties using live provenance tier (`hook`/`live_session_watcher`/`agy_bridge`/`admin_ui`/`api`)
      and strictly latest valid active timestamp (`host_recency`), keeping genuinely ambiguous multi-host ties unset.
    - Preserves a single normalized archive host (e.g. `s1`) only when no compute host was observed.
    """
    norm_written = normalize_host(written_on)
    if norm_written and norm_written not in ARCHIVE_HOSTS:
        return norm_written

    norm_hosts: set[str] = set()
    for raw in hosts:
        nh = normalize_host(raw)
        if nh:
            norm_hosts.add(nh)
    if not norm_hosts:
        return None

    compute_hosts = sorted(h for h in norm_hosts if h not in ARCHIVE_HOSTS)
    if not compute_hosts:
        return next(iter(norm_hosts)) if len(norm_hosts) == 1 else None
    if len(compute_hosts) == 1:
        return compute_hosts[0]

    narrowed = list(compute_hosts)
    cwd_s = str(cwd or "").strip()
    if cwd_s:
        if _WIN_CWD_RE.match(cwd_s):
            win_matches = [h for h in narrowed if h in WINDOWS_HOSTS]
            if len(win_matches) == 1:
                return win_matches[0]
            if win_matches:
                narrowed = win_matches
        elif cwd_s.startswith("/Users/") or cwd_s.startswith("-Users-"):
            mac_matches = [h for h in narrowed if h in MACOS_HOSTS]
            if len(mac_matches) == 1:
                return mac_matches[0]
            if mac_matches:
                narrowed = mac_matches
        elif cwd_s.startswith("/home/") or cwd_s.startswith("-home-"):
            linux_matches = [h for h in narrowed if h in LINUX_HOSTS or h.endswith(".wsl")]
            if len(linux_matches) == 1:
                return linux_matches[0]
            if linux_matches:
                narrowed = linux_matches

    if host_recency:
        best_tier = max((host_recency.get(h, (0, None))[0] for h in narrowed), default=0)
        if best_tier > 0:
            live_winners = [h for h in narrowed if host_recency.get(h, (0, None))[0] == best_tier]
            if len(live_winners) == 1:
                return live_winners[0]
            narrowed = live_winners
        timed = [
            (host_recency[h][1], h)
            for h in narrowed
            if h in host_recency and host_recency[h][1] is not None
        ]
        if timed:
            max_ts = max(t for t, _ in timed)
            ts_winners = [h for t, h in timed if t == max_ts]
            if len(ts_winners) == 1:
                return ts_winners[0]

    return None


def normalize_session_uid(
    raw: str | None,
) -> tuple[str | None, str | None, bool, str | None]:
    """Normalize a session identifier spelling into `(uid, parent_uid, subagent, alias)`.

    - Strips `cc-`, `cx-`, `mcp-` prefixes.
    - Splits composite subagent keys (`<parent>#agent-<id>`, `<parent>__subagent-<id>`) and `agent-<id>`.
    - Lowercases canonical `uid` and `parent_uid`.
    - Returns original stripped spelling as `alias` whenever it differs from canonical `uid` (case-insensitively).
    """
    if raw is None:
        return None, None, False, None
    original = str(raw).strip()
    if not original:
        return None, None, False, None
    bare = _UID_PREFIX_RE.sub("", original)
    subagent = False
    parent_uid: str | None = None
    if match := _AGENT_COMPOSITE_RE.match(bare):
        uid = match.group("agent").strip().lower()
        parent_uid = match.group("parent").strip().lower()
        subagent = True
    elif match := _BARE_AGENT_RE.match(bare):
        uid = match.group("agent").strip().lower()
        subagent = True
    else:
        uid = bare.strip().lower()
    if not uid:
        return None, None, False, None
    alias = original if original.lower() != uid else None
    return uid, parent_uid, subagent, alias


def valid_session_time(value: Any, *, now: datetime | None = None) -> datetime | None:
    """Parse a timestamp and enforce SessionManager's valid window `[2023-01-01, now + 1d]`."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    elif isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(float(value), tz=UTC)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        dt = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    else:
        return None
    ceiling = (now or datetime.now(UTC)) + SESSION_TIME_FUTURE_TOLERANCE
    return dt if SESSION_TIME_FLOOR <= dt <= ceiling else None


def cwd_from_path(address: str | None) -> str | None:
    """Extract a harness working-folder slug (`D--Dev-RAN`, `-home-alex-RAN`) from a file path."""
    if not address:
        return None
    parts = str(address).replace("/", "\\").split("\\")[:-1]
    for part in reversed(parts):
        if _CWD_SLUG_RE.match(part):
            return part
    return None


def host_from_path(
    address: str | None,
    known_hosts: Mapping[str, str] | Iterable[str] = (),
) -> str | None:
    """Extract origin host from path segments (`Codex-alex-mac`, `260729 Alex-Mac`).

    Never reads `file://<host>/` storage prefixes (storage location != origin host).
    Never reads CWD slugs (`D--Projects-12-261201-...`), transcript filenames, or
    dated project folders (`D:\\Projects\\12\\261201 Game Studio Creation Kit`).
    Only returns hosts confirmed against `known_hosts` when provided.
    """
    if not address:
        return None
    text = str(address)
    if text.lower().startswith("file://"):
        rest = text[7:]
        slash = rest.find("/")
        text = rest[slash:] if slash >= 0 else ""
    if isinstance(known_hosts, Mapping):
        lookup = {k.lower(): v for k, v in known_hosts.items()}
    else:
        lookup = {str(h).lower(): str(h) for h in known_hosts if str(h).strip()}

    raw_segments = [seg for seg in re.split(r"[\\/]+", text) if seg]
    found: str | None = None
    seen_project_ancestor = False

    for idx, raw_seg in enumerate(raw_segments):
        seg = raw_seg.strip()
        if not seg or (len(seg) == 2 and seg[1] == ":" and seg[0].isalpha()):
            continue
        is_last = idx == len(raw_segments) - 1
        if is_last:
            if _LOG_FILE_SUFFIX_RE.search(seg):
                continue
            seg = _ARCHIVE_SUFFIX_RE.sub("", seg).strip()
            if not seg:
                continue
        if _CWD_SLUG_RE.match(seg):
            seen_project_ancestor = True
            continue

        candidate: str | None = None
        is_dated = False
        if m := _HARNESS_HOST_SEG_RE.match(seg):
            candidate = m.group("host")
        elif m := _DATED_HOST_SEG_RE.match(seg):
            yymmdd = m.group("yymmdd")
            yy, mm, dd = int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6])
            if 20 <= yy <= 39 and 1 <= mm <= 12 and 1 <= dd <= 31:
                candidate = m.group("host")
                is_dated = True

        if candidate and not _UUID_LIKE_HOST_RE.match(candidate):
            if is_dated and seen_project_ancestor:
                pass
            elif lookup:
                low = candidate.lower()
                if low in lookup:
                    found = lookup[low]
            elif not _is_non_host_candidate(candidate, is_dated=is_dated):
                found = candidate

        if seg.lower() in _PROJECT_ANCESTORS:
            seen_project_ancestor = True

    return found


def evidence_hash(payload: Any) -> str:
    """Deterministic `sha256:...` digest for observation deduplication."""
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    else:
        raw = json.dumps(strip_nul(payload), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def store_trust_rank(source: str | None) -> int:
    """Lower rank means higher trust during metadata reconstruction."""
    if not source:
        return len(STORE_TRUST_ORDER) + 1
    return _STORE_RANK.get(str(source).strip().lower(), len(STORE_TRUST_ORDER))


def _is_paginated_codex(records: Sequence[Mapping[str, Any]], harness: str | None) -> bool:
    if harness != "cx" or not records:
        return False
    first = records[0]
    payload = first.get("payload")
    return (
        first.get("type") == "session_meta"
        and isinstance(payload, Mapping)
        and payload.get("history_mode") == "paginated"
        and all(row.get("ordinal") == idx for idx, row in enumerate(records))
    )


def _strip_codex_conversion_fields(record: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize benign Codex legacy-vs-paginated structural wrapper differences for prefix comparison."""
    out = {k: v for k, v in record.items() if k != "ordinal"}
    payload = out.get("payload")
    if isinstance(payload, Mapping):
        p = dict(payload)
        kind = out.get("type")
        if kind == "session_meta":
            for k in ("history_mode", "session_id", "subagent_history_start_ordinal"):
                p.pop(k, None)
        elif kind == "turn_context":
            p.pop("truncation_policy", None)
        elif kind == "compacted":
            for k in ("compaction_response_id", "latest_token_usage_record"):
                p.pop(k, None)
        elif kind == "response_item" and p.get("type") == "reasoning" and p.get("content") is None:
            p.pop("content", None)
        out["payload"] = p
    return out


def _is_codex_conversion(
    older: Sequence[Mapping[str, Any]],
    newer: Sequence[Mapping[str, Any]],
    harness: str | None,
    *,
    require_covered: bool = False,
) -> bool:
    if harness != "cx":
        return False
    if _is_paginated_codex(older, harness) or not _is_paginated_codex(newer, harness):
        return False
    left = list(older)
    omitted_ctx = any(r.get("type") == "turn_context" for r in left) and not any(
        r.get("type") == "turn_context" for r in newer
    )
    if omitted_ctx:
        left = [r for r in left if r.get("type") != "turn_context"]
    if require_covered and len(left) > len(newer):
        return False
    limit = min(len(left), len(newer))
    if limit == 0:
        return False
    for a, b in zip(left[:limit], newer[:limit]):
        na = _strip_codex_conversion_fields(a)
        nb = _strip_codex_conversion_fields(b)
        if na == nb:
            continue
        if (
            a.get("type") == "event_msg"
            and isinstance(b.get("payload"), Mapping)
            and b["payload"].get("type") == "item_completed"
        ):
            continue
        return False
    return True


def _repro_source_hashes(records: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    """Collect pre-repro content hash provenance declared on `session-repro` record(s) in `records`."""
    hashes: set[str] = set()
    for rec in records:
        if rec.get("type") != REPRO_RECORD_TYPE:
            continue
        repro = rec.get("repro")
        if not isinstance(repro, Mapping):
            continue
        sh = repro.get("source_hash")
        if isinstance(sh, str) and sh.strip():
            hashes.add(sh.strip())
        raw_list = repro.get("source_hashes")
        if isinstance(raw_list, (list, tuple, set, frozenset)):
            for h in raw_list:
                if isinstance(h, str) and h.strip():
                    hashes.add(h.strip())
    return frozenset(hashes)


def _analyze_transcript_copies(
    copies: Sequence[Mapping[str, Any]],
) -> tuple[int, list[list[Mapping[str, Any]]], list[set[int]]]:
    """Select the canonical copy index and compute repro-provenance supersession relations."""
    n = len(copies)
    recs: list[list[Mapping[str, Any]]] = [list(item["records"]) for item in copies]
    ids = [
        (
            item.get("uid"),
            item.get("harness"),
            item.get("parent_uid"),
            bool(item.get("subagent")),
        )
        for item in copies
    ]
    prov = [_repro_source_hashes(r) for r in recs]
    supersedes: list[set[int]] = [set() for _ in range(n)]

    if any(prov):
        rec_hashes = [evidence_hash(r) for r in recs]
        for a in range(n):
            if not prov[a]:
                continue
            for b in range(n):
                if a == b or ids[a] != ids[b]:
                    continue
                if rec_hashes[b] != rec_hashes[a] and rec_hashes[b] in prov[a] and rec_hashes[a] not in prov[b]:
                    supersedes[a].add(b)

        # Propagate through chains (`a` supersedes `b`, `b` supersedes `c`) and copies strictly covered
        # by a superseded raw copy (identical, strict prefix, or narrower legacy Codex conversion).
        changed = True
        while changed:
            changed = False
            for a in range(n):
                if not supersedes[a]:
                    continue
                additions: set[int] = set()
                for b in supersedes[a]:
                    for c in supersedes[b]:
                        if c != a and c not in supersedes[a] and a not in supersedes[c]:
                            additions.add(c)
                    for c in range(n):
                        if c == a or c == b or c in supersedes[a] or ids[c] != ids[b]:
                            continue
                        if a in supersedes[c] or rec_hashes[c] == rec_hashes[a]:
                            continue
                        rc, rb = recs[c], recs[b]
                        if (
                            rc == rb
                            or (len(rc) < len(rb) and rc == rb[: len(rc)])
                            or _is_codex_conversion(rc, rb, copies[b].get("harness"), require_covered=True)
                        ):
                            additions.add(c)
                if additions:
                    supersedes[a].update(additions)
                    changed = True

    superseded_idx = {b for targets in supersedes for b in targets}
    cand_idx = max(
        range(n),
        key=lambda i: (
            0 if i in superseded_idx else 1,
            len(recs[i]),
            1 if _is_paginated_codex(recs[i], copies[i].get("harness")) else 0,
            str(copies[i]["source"]),
        ),
    )
    return cand_idx, recs, supersedes


def compare_transcript_copies(copies: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare multiple transcript copies of the same session without discarding conflicts.

    Each item in `copies` must supply:
      - `source`: str
      - `records`: Sequence[Mapping[str, Any]]
      - `uid`: str
      - `harness`: str | None
      - optional `parent_uid`: str | None, `subagent`: bool, `content_hash`: str
    """
    if not copies:
        return {"status": "unavailable", "canonical_source": "", "copies": []}

    cand_idx, recs, supersedes = _analyze_transcript_copies(copies)
    candidate = copies[cand_idx]
    cand_records = recs[cand_idx]
    cand_id = (
        candidate.get("uid"),
        candidate.get("harness"),
        candidate.get("parent_uid"),
        bool(candidate.get("subagent")),
    )
    cand_hash = candidate.get("content_hash")

    results: list[dict[str, Any]] = []
    conflict = False
    for i, item in enumerate(copies):
        other = recs[i]
        item_id = (
            item.get("uid"),
            item.get("harness"),
            item.get("parent_uid"),
            bool(item.get("subagent")),
        )
        same_id = item_id == cand_id
        if not same_id:
            relation = "conflict"
            conflict = True
        elif i == cand_idx:
            relation = "canonical"
        elif cand_hash and item.get("content_hash") == cand_hash:
            relation = "identical"
        elif other == cand_records:
            relation = "same_records"
        elif i in supersedes[cand_idx]:
            relation = "superseded"
        elif len(other) <= len(cand_records) and other == cand_records[: len(other)]:
            relation = "prefix"
        elif _is_codex_conversion(other, cand_records, candidate.get("harness")) or _is_codex_conversion(
            cand_records, other, candidate.get("harness")
        ):
            relation = "native_format_conversion"
        else:
            relation = "conflict"
            conflict = True
        results.append(
            {
                "source": str(item["source"]),
                "relation": relation,
                "records": len(other),
            }
        )

    return {
        "status": "conflict" if conflict else "ready",
        "canonical_source": "" if conflict else str(candidate["source"]),
        "copies": results,
    }


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    return int(value)


def reconstruct_session(
    uid: str,
    existing: Mapping[str, Any] | None,
    observations: Sequence[Mapping[str, Any]],
    *,
    known_hosts: Mapping[str, str] | Iterable[str] = (),
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reconstruct canonical LD 0.4.1 session fields from existing state + all observations.

    Rules preserved from SessionManager's Registry:
      - Trust-ordered ownership (`sd_agents` > `hook` > `api` > `files`/`index` > `timeline` > `textlake` > `sessioner` > `everything` > `openviking`).
      - Span widens to `[min(valid_starts), max(valid_ends)]` inside `[2023-01-01, now + 1d]`.
      - Counts (`turns`, `messages`, `human`) take the largest value reported across copies.
      - `topic` takes the longest non-empty human prompt; human-edited `display_name` is preserved.
      - `models`, `aliases`, `hosts`, `stores`, `source_roots` are unions (with `hosts` normalized to canonical lowercase short hostnames).
      - `host` is path-origin compute host if confirmed, else the unique compute host (filtering archive NAS hosts `s1`/`s2`/`s9`),
        disambiguated by `cwd` and most recent active host copy, else single archive host if archive-only, else None when genuinely ambiguous.
    """
    existing = existing or {}
    old_data = dict(existing.get("data") or {})
    old_meta = dict(existing.get("meta") or {})

    ordered = sorted(
        observations,
        key=lambda obs: (
            store_trust_rank(obs.get("source")),
            str(obs.get("observed_at") or ""),
            str(obs.get("source_id") or ""),
        ),
    )

    harness = normalize_harness(old_meta.get("harness") or existing.get("kind"))
    parent_uid_raw = old_meta.get("parent_uid")
    parent_uid, _, parent_sub, _ = normalize_session_uid(parent_uid_raw)
    if parent_uid == uid:
        parent_uid = None
    subagent = bool(old_data.get("subagent") or parent_sub or parent_uid)

    cwd = old_data.get("cwd")
    title = old_data.get("title")
    topic = old_data.get("topic") or ""
    sidechain_only = old_data.get("sidechain_only")

    turns = _int_or_none(old_data.get("turns"))
    messages = _int_or_none(old_data.get("messages"))
    human = _int_or_none(old_data.get("human"))

    models: set[str] = {str(m) for m in (old_data.get("models") or ()) if m}
    aliases: set[str] = {str(a) for a in (old_meta.get("aliases") or ()) if a and str(a).lower() != uid}
    hosts: set[str] = set()
    for raw_h in old_meta.get("hosts") or ():
        nh = normalize_host(raw_h)
        if nh:
            hosts.add(nh)
    old_host = normalize_host(old_data.get("host"))
    if old_host:
        hosts.add(old_host)
    stores: list[str] = [str(s) for s in (old_meta.get("stores") or ()) if s]
    source_roots: set[str] = {str(r) for r in (old_data.get("source_roots") or ()) if r}
    if old_data.get("source_root"):
        source_roots.add(str(old_data["source_root"]))

    written_on: str | None = None
    canonical_source: str | None = old_data.get("canonical_source")
    copy_status: str | None = old_data.get("copy_status")
    has_conflict = copy_status == "conflict"
    has_transcript = False

    host_recency: dict[str, tuple[int, datetime | None]] = {}

    def _record_host_recency(host_val: str | None, *, tier: int, ts: datetime | None) -> None:
        if not host_val or host_val in ARCHIVE_HOSTS:
            return
        prev = host_recency.get(host_val)
        if prev is None:
            host_recency[host_val] = (tier, ts)
            return
        prev_tier, prev_ts = prev
        best_tier = max(prev_tier, tier)
        if prev_ts is None:
            best_ts = ts
        elif ts is None:
            best_ts = prev_ts
        else:
            best_ts = max(prev_ts, ts)
        host_recency[host_val] = (best_tier, best_ts)

    old_src = str(old_meta.get("source") or "").strip().lower()
    if old_host and old_host not in ARCHIVE_HOSTS and old_src in _LIVE_HOST_STORES:
        old_live_ts = valid_session_time(
            old_meta.get("last_live_at") or existing.get("span_end") or existing.get("span_start"),
            now=now,
        )
        _record_host_recency(old_host, tier=1, ts=old_live_ts)

    starts: list[datetime] = []
    ends: list[datetime] = []
    for k, bucket in (("span_start", starts), ("span_end", ends)):
        dt = valid_session_time(existing.get(k), now=now)
        if dt is not None:
            bucket.append(dt)

    # First pass: collect known hosts across observations so path extraction only confirms known hosts.
    host_lookup: dict[str, str] = {}
    if isinstance(known_hosts, Mapping):
        for k, v in known_hosts.items():
            nk = normalize_host(k)
            nv = normalize_host(v)
            if nk and nv:
                host_lookup[nk] = nv
    else:
        for h in known_hosts:
            nh = normalize_host(h)
            if nh:
                host_lookup[nh] = nh
    for h in hosts:
        host_lookup[h] = h
    for obs in ordered:
        for h in [obs.get("host"), *(obs.get("hosts") or ())]:
            nh = normalize_host(h)
            if nh:
                host_lookup[nh] = nh

    for obs in ordered:
        src = str(obs.get("source") or "").strip()
        if src and src not in stores:
            stores.append(src)
        for st in obs.get("stores") or ():
            st_s = str(st).strip()
            if st_s and st_s not in stores:
                stores.append(st_s)

        obs_harness = normalize_harness(obs.get("harness"))
        if obs_harness and (harness is None or store_trust_rank(src) < store_trust_rank(old_meta.get("harness_source"))):
            harness = obs_harness

        obs_parent_raw = obs.get("parent_uid")
        obs_p, _, obs_psub, _ = normalize_session_uid(obs_parent_raw)
        if obs_p and obs_p != uid and parent_uid is None:
            parent_uid = obs_p
        if obs.get("subagent") or obs_psub or obs_p:
            subagent = True

        addr = obs.get("address") or obs.get("source_id")
        obs_cwd = obs.get("cwd") or cwd_from_path(addr)
        if obs_cwd and not cwd:
            cwd = str(obs_cwd)

        obs_title = obs.get("title")
        if obs_title and not title:
            title = str(obs_title)

        obs_topic = obs.get("topic")
        if obs_topic and len(str(obs_topic)) > len(topic):
            topic = str(obs_topic)

        if sidechain_only is None and obs.get("sidechain_only") is not None:
            sidechain_only = bool(obs["sidechain_only"])

        for val, cur_name in (
            (_int_or_none(obs.get("turns")), "turns"),
            (_int_or_none(obs.get("messages")), "messages"),
            (_int_or_none(obs.get("human")), "human"),
        ):
            if val is not None:
                if cur_name == "turns" and (turns is None or val > turns):
                    turns = val
                elif cur_name == "messages" and (messages is None or val > messages):
                    messages = val
                elif cur_name == "human" and (human is None or val > human):
                    human = val

        for m in obs.get("models") or ():
            if m:
                models.add(str(m))
        for a in obs.get("aliases") or ():
            if a and str(a).strip().lower() != uid:
                aliases.add(str(a).strip())
        if obs.get("raw_uid") and str(obs["raw_uid"]).strip().lower() != uid:
            aliases.add(str(obs["raw_uid"]).strip())

        obs_host = normalize_host(obs.get("host"))
        if obs_host:
            hosts.add(obs_host)
            obs_tier = 1 if src.lower() in _LIVE_HOST_STORES else 0
            obs_ts = valid_session_time(
                obs.get("ended_at")
                or obs.get("end_ts")
                or obs.get("observed_at")
                or obs.get("began_at")
                or obs.get("start_ts"),
                now=now,
            )
            _record_host_recency(obs_host, tier=obs_tier, ts=obs_ts)
        for h in obs.get("hosts") or ():
            nh = normalize_host(h)
            if nh:
                hosts.add(nh)
        path_host = normalize_host(host_from_path(addr, host_lookup))
        if path_host:
            hosts.add(path_host)
            if path_host not in ARCHIVE_HOSTS:
                written_on = written_on or path_host

        if obs.get("source_root"):
            source_roots.add(str(obs["source_root"]))
        for sr in obs.get("source_roots") or ():
            if sr:
                source_roots.add(str(sr))

        began = valid_session_time(obs.get("began_at") or obs.get("start_ts"), now=now)
        ended = valid_session_time(obs.get("ended_at") or obs.get("end_ts"), now=now)
        if began is not None:
            starts.append(began)
            if ended is None:
                ends.append(began)
        if ended is not None:
            ends.append(ended)
            if began is None:
                starts.append(ended)

        rel = obs.get("relation")
        if rel == "conflict":
            has_conflict = True
        elif rel == "canonical" and addr:
            canonical_source = str(addr)
            has_transcript = True
        elif rel in ("identical", "same_records", "prefix", "native_format_conversion", "superseded"):
            has_transcript = True

    span_start = min(starts) if starts else None
    span_end = max(ends) if ends else None
    if span_start and span_end and span_end < span_start:
        span_end = span_start

    resolved_host = resolve_session_host(
        hosts,
        cwd=cwd,
        written_on=written_on,
        host_recency=host_recency,
    )
    if resolved_host:
        hosts.add(resolved_host)

    if has_conflict:
        resolved_copy_status = "conflict"
    elif has_transcript or canonical_source:
        resolved_copy_status = "ready"
    else:
        resolved_copy_status = "metadata_only"

    # Preserve human-edited display_name (and any existing `[Retired ` title) outside automated derivation.
    had_name = old_meta.get("display_name")
    old_named = old_meta.get("named")
    is_human_name = bool(
        existing
        and had_name
        and had_name not in (uid, old_named, old_data.get("topic"), old_data.get("title"), first_line(old_data.get("title")))
    )
    derived_name = first_line(title) or first_line(topic) or uid
    if is_retired_session_title(had_name) and not is_retired_session_title(derived_name):
        display_name = str(had_name)
    else:
        display_name = str(had_name) if is_human_name else derived_name
    if is_retired_session_title(old_data.get("title")) and not is_retired_session_title(title):
        title = str(old_data["title"])

    sorted_roots = sorted(source_roots)
    data: dict[str, Any] = {
        **old_data,
        **{
            k: v
            for k, v in {
                "title": title,
                "topic": topic or None,
                "cwd": cwd,
                "host": resolved_host,
                "models": sorted(models) or None,
                "turns": turns,
                "messages": messages,
                "human": human,
                "subagent": subagent,
                "sidechain_only": sidechain_only,
                "source_root": sorted_roots[0] if sorted_roots else None,
                "source_roots": sorted_roots or None,
                "canonical_source": canonical_source,
                "copy_status": resolved_copy_status,
            }.items()
            if v is not None
        },
    }
    if resolved_host is None and "host" in data:
        data.pop("host", None)

    meta: dict[str, Any] = {
        **old_meta,
        "uid": uid,
        "display_name": display_name,
        "stores": stores,
    }
    if harness:
        meta["harness"] = harness
    if parent_uid:
        meta["parent_uid"] = parent_uid
    if aliases:
        meta["aliases"] = sorted(aliases)
    if hosts:
        meta["hosts"] = sorted(hosts)
    else:
        meta.pop("hosts", None)
    if not is_human_name:
        meta["named"] = display_name

    clean_data = strip_nul(data)
    clean_meta = strip_nul(meta)
    old_recon = old_meta.get("reconstructed_at")

    # Preserve existing `reconstructed_at` (do not churn volatile timestamps) when nothing semantically changed.
    semantic_unchanged = False
    if existing:
        old_harness_norm = normalize_harness(old_meta.get("harness") or existing.get("kind"))
        old_puid_norm, _, _, _ = normalize_session_uid(old_meta.get("parent_uid"))
        if old_puid_norm == uid:
            old_puid_norm = None
        old_span_start = valid_session_time(existing.get("span_start"), now=now)
        old_span_end = valid_session_time(existing.get("span_end"), now=now)
        clean_old_data = strip_nul(old_data)
        clean_old_meta = strip_nul(old_meta)
        old_meta_cmp = {k: v for k, v in clean_old_meta.items() if k != "reconstructed_at"}
        new_meta_cmp = {k: v for k, v in clean_meta.items() if k != "reconstructed_at"}
        semantic_unchanged = (
            clean_data == clean_old_data
            and new_meta_cmp == old_meta_cmp
            and span_start == old_span_start
            and span_end == old_span_end
            and harness == old_harness_norm
            and parent_uid == old_puid_norm
            and subagent == bool(clean_old_data.get("subagent"))
        )

    if semantic_unchanged:
        if old_recon is not None:
            clean_meta["reconstructed_at"] = strip_nul(old_recon)
        else:
            clean_meta.pop("reconstructed_at", None)
    else:
        clean_meta["reconstructed_at"] = (now or datetime.now(UTC)).astimezone(UTC).isoformat()

    return {
        "uid": uid,
        "harness": harness,
        "parent_uid": parent_uid,
        "subagent": subagent,
        "span_start": span_start,
        "span_end": span_end,
        "data": clean_data,
        "meta": clean_meta,
    }


@dataclass
class ParsedSessionFile:
    """Unified parsed representation of a JSONL session file shared by Dagster26 and sessions-clean."""

    path: str
    harness: str | None
    uid: str | None
    raw_uid: str | None
    uid_alias: str | None
    parent_uid: str | None
    subagent: bool
    sidechain_only: bool
    turns: int
    human_messages: tuple[str, ...]
    typed_topic: str
    ignored_prompts: tuple[str, ...]
    title: str | None
    topic: str | None
    name: str | None
    display_name: str | None
    normalized_name: str
    cwd: str | None
    models: tuple[str, ...]
    times: tuple[datetime, ...]
    span_start: datetime | None
    span_end: datetime | None
    line_count: int
    end_bytes: int
    file_size: int
    messages: tuple[Any, ...] = ()
    lines: tuple[dict[str, Any], ...] = ()
    content_hash: str | None = None

    def to_copy_descriptor(self, source: str | None = None) -> dict[str, Any]:
        """Build a copy descriptor dict for `compare_transcript_copies` / `diff_transcript_copies`."""
        return {
            "source": source if source is not None else self.path,
            "records": self.lines,
            "uid": self.uid or "",
            "harness": self.harness,
            "parent_uid": self.parent_uid,
            "subagent": self.subagent,
            "content_hash": self.content_hash,
        }


def parse_session_file(
    path: str | Path,
    *,
    offset_bytes: int = 0,
    offset_lines: int = 0,
    harness: str | None = None,
    uid: str | None = None,
    keep_lines: bool = False,
    keep_messages: bool = False,
    compute_hash: bool = False,
    strict: bool = False,
) -> ParsedSessionFile:
    """Parse a JSONL session file using one shared `SessionHandler` + registry code path.

    Used identically by `Dagster26` (`sessions/importer.py`) and `RAN/Hosts/tui/sessions-clean.py`.
    - When `strict=True`, raises `ValueError` on empty files or unrecognized harnesses.
    - When `strict=False`, returns an empty/unrecognized `ParsedSessionFile` cleanly for incremental pipelines.
    """
    from ..fs.handlers import SNIFF, SessionHandler

    fp = Path(path).absolute()
    file_size = fp.stat().st_size
    slim = not keep_lines and not keep_messages and not compute_hash
    if slim and offset_bytes == 0:
        new_lines: list[dict[str, Any]] = []
        at = 0
        sniffed_harness: str | None = normalize_harness(harness)
        keeper = (
            getattr(SessionHandler, SessionHandler.KEPT[sniffed_harness])
            if sniffed_harness in SessionHandler.KEPT
            else None
        )
        with SessionHandler.open_binary(fp) as stream:
            for raw in stream:
                has_nl = raw.endswith(b"\n")
                stripped = raw.strip()
                if not stripped:
                    if has_nl:
                        at += len(raw)
                    continue
                try:
                    value = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    if has_nl:
                        at += len(raw)
                        continue
                    break
                at += len(raw)
                if not isinstance(value, dict):
                    continue
                if keeper is None and sniffed_harness is None and len(new_lines) == SNIFF:
                    sniffed_harness = normalize_harness(SessionHandler._harness(tuple(new_lines)))
                    keeper = (
                        getattr(SessionHandler, SessionHandler.KEPT[sniffed_harness])
                        if sniffed_harness in SessionHandler.KEPT
                        else (lambda m: m)
                    )
                    new_lines = [keeper(m) for m in new_lines]
                new_lines.append(keeper(value) if keeper else value)
        end_bytes = at
        resolved_harness = sniffed_harness or (
            normalize_harness(SessionHandler._harness(tuple(new_lines[:SNIFF]))) if new_lines else None
        )
    else:
        new_lines, end_bytes = SessionHandler.read_lines(fp, offset_bytes=offset_bytes)
        resolved_harness = normalize_harness(harness)
        if not resolved_harness and new_lines:
            resolved_harness = normalize_harness(SessionHandler._harness(tuple(new_lines[:SNIFF])))
        if not resolved_harness and offset_bytes > 0:
            resolved_harness = normalize_harness(SessionHandler.sniff(fp))

    if not new_lines:
        if strict:
            raise ValueError(f"{fp}: session file is empty")
        norm_uid, comp_parent, comp_sub, uid_alias = normalize_session_uid(uid)
        return ParsedSessionFile(
            path=str(fp),
            harness=resolved_harness,
            uid=norm_uid,
            raw_uid=uid,
            uid_alias=uid_alias,
            parent_uid=comp_parent,
            subagent=comp_sub,
            sidechain_only=False,
            turns=0,
            human_messages=(),
            typed_topic="",
            ignored_prompts=(),
            title=None,
            topic=None,
            name=None,
            display_name=norm_uid,
            normalized_name="",
            cwd=cwd_from_path(str(fp)),
            models=(),
            times=(),
            span_start=None,
            span_end=None,
            line_count=0,
            end_bytes=end_bytes,
            file_size=file_size,
        )

    if not resolved_harness or resolved_harness not in SessionHandler.TURNS:
        if strict:
            raise ValueError(f"{fp}: its messages name no harness")
        return ParsedSessionFile(
            path=str(fp),
            harness=None,
            uid=None,
            raw_uid=None,
            uid_alias=None,
            parent_uid=None,
            subagent=False,
            sidechain_only=False,
            turns=0,
            human_messages=(),
            typed_topic="",
            ignored_prompts=(),
            title=None,
            topic=None,
            name=None,
            display_name=None,
            normalized_name="",
            cwd=cwd_from_path(str(fp)),
            models=(),
            times=(),
            span_start=None,
            span_end=None,
            line_count=len(new_lines),
            end_bytes=end_bytes,
            file_size=file_size,
            lines=tuple(new_lines) if keep_lines else (),
            content_hash=evidence_hash(new_lines) if (compute_hash or keep_lines) else None,
        )

    line_tuple = tuple(new_lines)
    turns_seq = getattr(SessionHandler, SessionHandler.TURNS[resolved_harness])(line_tuple)
    human_msgs = SessionHandler.human_messages(turns_seq)
    typed_topic = SessionHandler._topic(turns_seq)

    parent_fn = SessionHandler.PARENT.get(resolved_harness)
    handler_parent, handler_subagent = (
        getattr(SessionHandler, parent_fn)(line_tuple) if parent_fn else (None, False)
    )
    mainline = any(m.get("isSidechain") is False for m in line_tuple)
    sidechain = any(m.get("isSidechain") is True for m in line_tuple)
    sidechain_only = sidechain and not mainline

    all_msgs: list[Any] = []
    if resolved_harness in ("cc", "cx"):
        parsed, all_msgs = SessionHandler.parse_messages(
            resolved_harness,
            new_lines,
            offset=offset_lines,
            uid=uid,
        )
        raw_uid = parsed.get("uid")
        raw_parent = parsed.get("parent_uid") or handler_parent
        title = repair_truncated_title(strip_nul(parsed.get("title"))) if parsed.get("title") else None
        topic = repair_truncated_title(strip_nul(parsed.get("topic"))) if parsed.get("topic") else None
        parsed_name = repair_truncated_title(strip_nul(parsed.get("name")), longer_source=topic) if parsed.get("name") else None
        cwd = strip_nul(parsed.get("cwd")) if parsed.get("cwd") else cwd_from_path(str(fp))
        models = tuple(sorted(str(m) for m in (parsed.get("models") or ()) if m))
        raw_times = parsed.get("times") or ()
    else:
        from uuid import uuid5
        from ..fs.handlers import NAMESPACE, Record
        from ..gppu import TimeSpan

        raw_uid = getattr(SessionHandler, SessionHandler.UID[resolved_harness])(line_tuple, fp) or uid
        raw_parent = handler_parent
        title = None
        topic = typed_topic or None
        parsed_name = typed_topic or raw_uid
        cwd = cwd_from_path(str(fp))
        models = tuple(SessionHandler._models(line_tuple))
        raw_times = tuple(SessionHandler._timestamps(line_tuple))
        if keep_messages:
            msg_uid_base = str(raw_uid or fp.stem)
            for idx, turn in enumerate(turns_seq, offset_lines + 1):
                muid = str(uuid5(NAMESPACE, f"{resolved_harness}/{msg_uid_base}/{idx}"))
                preview_src = (
                    (SessionHandler.typed(turn.text) or turn.text)
                    if turn.role == "user"
                    else turn.text
                )
                all_msgs.append(
                    Record(
                        type=turn.role,
                        span=TimeSpan(ts=turn.timestamp) if turn.timestamp else None,
                        name=first_line(preview_src) or turn.role,
                        data=strip_nul({"role": turn.role, "content": turn.text}),
                        meta={"uid": muid, "line": idx},
                    )
                )

    norm_uid, comp_parent, comp_sub, uid_alias = normalize_session_uid(raw_uid)
    norm_parent, _, parent_sub, _ = normalize_session_uid(raw_parent or comp_parent)
    if norm_parent and norm_parent == norm_uid:
        norm_parent = None
    is_subagent = bool(handler_subagent or comp_sub or parent_sub or norm_parent)

    valid_times = tuple(
        vt for t in raw_times if (vt := valid_session_time(t)) is not None
    )
    span_start = min(valid_times) if valid_times else None
    span_end = max(valid_times) if valid_times else None

    span_obj = SessionHandler.spanning(valid_times)
    normalized_name = SessionHandler.normalized_name(fp, norm_uid, turns_seq, span_obj)
    ignored_prompts = (topic,) if (topic and not typed_topic) else ()
    display_name = (
        first_line(title)
        or first_line(parsed_name)
        or first_line(topic)
        or norm_uid
    )

    return ParsedSessionFile(
        path=str(fp),
        harness=resolved_harness,
        uid=norm_uid,
        raw_uid=str(raw_uid) if raw_uid is not None else None,
        uid_alias=uid_alias,
        parent_uid=norm_parent,
        subagent=is_subagent,
        sidechain_only=sidechain_only,
        turns=len(turns_seq),
        human_messages=human_msgs,
        typed_topic=typed_topic,
        ignored_prompts=ignored_prompts,
        title=title,
        topic=topic,
        name=parsed_name,
        display_name=display_name,
        normalized_name=normalized_name,
        cwd=cwd,
        models=models,
        times=valid_times,
        span_start=span_start,
        span_end=span_end,
        line_count=len(new_lines),
        end_bytes=end_bytes,
        file_size=file_size,
        messages=tuple(all_msgs) if keep_messages else (),
        lines=line_tuple if keep_lines else (),
        content_hash=evidence_hash(new_lines) if (compute_hash or keep_lines) else None,
    )


def _record_summary(record: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(record, Mapping):
        return {}
    payload = record.get("payload") if isinstance(record.get("payload"), Mapping) else {}
    return {
        "type": record.get("type") or payload.get("type"),
        "timestamp": record.get("timestamp") or record.get("ts"),
        "uuid": record.get("uuid") or payload.get("id"),
    }


def diff_transcript_copies(copies: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare transcript copies and attach first-divergence details for any conflicting copies."""
    compared = compare_transcript_copies(copies)
    if compared["status"] != "conflict" or len(copies) < 2:
        return compared

    cand_idx, recs, _ = _analyze_transcript_copies(copies)
    candidate = copies[cand_idx]
    cand_records = recs[cand_idx]
    by_source = {str(item["source"]): item for item in copies}

    for entry in compared["copies"]:
        if entry["relation"] != "conflict":
            continue
        item = by_source.get(entry["source"])
        if not item:
            continue
        other = list(item["records"])
        limit = min(len(cand_records), len(other))
        diff_idx = limit
        for idx in range(limit):
            if cand_records[idx] != other[idx]:
                diff_idx = idx
                break
        entry["divergence"] = {
            "against": str(candidate["source"]),
            "first_diff_line": diff_idx + 1,
            "common_prefix_lines": diff_idx,
            "candidate_record": _record_summary(cand_records[diff_idx] if diff_idx < len(cand_records) else None),
            "copy_record": _record_summary(other[diff_idx] if diff_idx < len(other) else None),
        }
    return compared


def _transcript_record_key(harness: str | None, record: Mapping[str, Any]) -> tuple[str, str]:
    if harness == "cc":
        rec_uuid = record.get("uuid")
        if isinstance(rec_uuid, str) and rec_uuid.strip():
            return ("uuid", rec_uuid.strip())
        return ("hash", evidence_hash(record))
    if harness == "cx":
        return ("hash", evidence_hash(_strip_codex_conversion_fields(record)))
    return ("hash", evidence_hash(record))


def merge_transcript_records(
    harness: str | None,
    target_records: Sequence[Mapping[str, Any]],
    source_records: Sequence[Mapping[str, Any]],
    *,
    target_uid: str | None = None,
    same_session: bool = True,
) -> list[dict[str, Any]]:
    """Merge two JSONL transcript record lists without losing unique records.

    - For `same_session=True`: returns the longer sequence verbatim on identical/prefix/Codex-conversion copies;
      on diverged copies, keeps the exact common prefix + target tail + unseen source records in order.
    - For `same_session=False` (combining distinct sessions): keeps all target records and appends unseen
      source records (skipping duplicate Codex `session_meta` headers and aligning Claude Code `sessionId`
      to `target_uid` on non-subagent records).
    """
    norm_harness = normalize_harness(harness)
    target = [dict(r) for r in target_records]
    source = [dict(r) for r in source_records]

    if not source:
        return target
    if not target:
        if not same_session and norm_harness == "cc" and target_uid:
            return [
                ({**r, "sessionId": target_uid} if ("sessionId" in r and not r.get("agentId")) else r)
                for r in source
            ]
        return source

    if same_session:
        if len(source) <= len(target) and source == target[: len(source)]:
            return target
        if len(target) <= len(source) and target == source[: len(target)]:
            return source
        target_prov = _repro_source_hashes(target)
        source_prov = _repro_source_hashes(source)
        if target_prov or source_prov:
            target_hash = evidence_hash(target)
            source_hash = evidence_hash(source)
            if source_hash in target_prov and target_hash not in source_prov:
                return target
            if target_hash in source_prov and source_hash not in target_prov:
                return source
        if _is_codex_conversion(source, target, norm_harness, require_covered=True):
            return target
        if _is_codex_conversion(target, source, norm_harness, require_covered=True):
            return source

    paginated = _is_paginated_codex(target, norm_harness)
    has_session_meta = norm_harness == "cx" and any(r.get("type") == "session_meta" for r in target)

    prefix_len = 0
    if same_session:
        limit = min(len(target), len(source))
        while prefix_len < limit and target[prefix_len] == source[prefix_len]:
            prefix_len += 1

    seen: set[tuple[str, str]] = {_transcript_record_key(norm_harness, r) for r in target}
    merged = list(target)

    for rec in source[prefix_len:]:
        if norm_harness == "cx" and has_session_meta and rec.get("type") == "session_meta":
            continue
        out = dict(rec)
        if not same_session and norm_harness == "cc" and target_uid and not out.get("agentId") and "sessionId" in out:
            out["sessionId"] = target_uid
        key = _transcript_record_key(norm_harness, out)
        if key in seen:
            continue
        seen.add(key)
        merged.append(out)

    if paginated:
        merged = [{**r, "ordinal": idx} for idx, r in enumerate(merged)]
    return merged


def _file_uri_to_folder(uri: str) -> str:
    """Convert an Antigravity `file:///D:/Dev/RAN` or `file:///home/alex/RAN` workspace URI to a folder path."""
    from urllib.parse import unquote

    text = unquote(str(uri or "").strip())
    if text.lower().startswith("file:///"):
        body = text[8:]
        # Windows drive path `D:/...` vs POSIX `/home/...`
        if len(body) >= 2 and body[1] == ":":
            return body.rstrip("/") or body
        return "/" + body.lstrip("/").rstrip("/")
    return text.rstrip("/")


def read_agy_summaries(root: str | Path) -> dict[str, dict[str, Any]]:
    """Read Antigravity `conversation_summaries.db` read-only, keyed by lowercased conversation UUID.

    Returns `{uid: {title, preview, cwd, step_count, parent_id, nesting_depth, modified}}`.
    """
    import sqlite3

    sdb = Path(root) / "conversation_summaries.db"
    if not sdb.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    con = sqlite3.connect(f"file:{sdb}?mode=ro", uri=True, timeout=2.0)
    try:
        rows = con.execute(
            "SELECT conversation_id, title, preview, step_count, workspace_uris, "
            "parent_conversation_id, nesting_depth, last_modified_time "
            "FROM conversation_summaries"
        ).fetchall()
    finally:
        con.close()

    for cid, title, preview, steps, ws_raw, parent_id, depth, modified in rows:
        uid = str(cid or "").strip().lower()
        if not uid:
            continue
        cwd = ""
        if isinstance(ws_raw, str) and ws_raw.strip():
            try:
                uris = json.loads(ws_raw)
            except json.JSONDecodeError:
                uris = []
            if isinstance(uris, list):
                for u in uris:
                    if isinstance(u, str) and u.strip():
                        cwd = _file_uri_to_folder(u)
                        if cwd:
                            break
        title_txt = str(title or "").strip()
        preview_txt = str(preview or "").strip()
        parent_txt = str(parent_id or "").strip().lower()
        out[uid] = {
            "title": title_txt,
            "preview": preview_txt,
            "cwd": cwd,
            "step_count": int(steps or 0),
            "parent_id": parent_txt or None,
            "nesting_depth": int(depth or 0),
            "modified": valid_session_time(modified),
        }
    return out
