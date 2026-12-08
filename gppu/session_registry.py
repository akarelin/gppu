"""Shared SessionManager Session Registry primitives (zero optional dependencies).

Consolidates canonical session identity normalization, multi-store provenance merging,
time validation, path-derived cwd/host extraction, and multi-copy transcript comparison
for Linked Data 0.4.0 (`sessions.sessions` 0x2001 and `sessions.instances` 0x200A).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

SESSION_TIME_FLOOR = datetime(2023, 1, 1, tzinfo=UTC)
SESSION_TIME_FUTURE_TOLERANCE = timedelta(days=1)
NAME_LIMIT = 200

_AGENT_COMPOSITE_RE = re.compile(
    r"^(?P<parent>[0-9a-fA-F-]{36})(?:#agent-|__subagent-)(?P<agent>.+)$"
)
_BARE_AGENT_RE = re.compile(r"^agent-(?P<agent>.+)$", re.I)
_UID_PREFIX_RE = re.compile(r"^(?:cc|cx|mcp)-", re.I)
_CWD_SLUG_RE = re.compile(r"^(?:[A-Za-z]--|-(?:home|Users)-)")
_HOST_IN_PATH_RE = re.compile(
    r"(?:Codex|Claude Code|Claude|Hermes|OpenClaw|Langfuse)[ _-]([A-Za-z][A-Za-z0-9-]*)"
    r"|\d{6}[ _-]([A-Za-z][A-Za-z0-9-]*)"
)

HARNESS_ALIASES: dict[str, str] = {
    "cc": "cc",
    "claude": "cc",
    "claude-code": "cc",
    "claude_code": "cc",
    "claude-code-subagent": "cc",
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
}

STORE_TRUST_ORDER: tuple[str, ...] = (
    "sd_agents",
    "hook",
    "api",
    "files",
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


def first_line(text: str | None, limit: int = NAME_LIMIT) -> str:
    """First non-empty line of text, NUL-free and clipped to `limit`."""
    if not text:
        return ""
    for line in str(text).replace("\x00", "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:limit]
    return ""


def normalize_harness(raw: str | None) -> str | None:
    """Normalize legacy and short harness spellings to canonical LD 0.4.0 slugs."""
    if raw is None:
        return None
    cleaned = str(raw).strip().lower()
    if not cleaned:
        return None
    if cleaned in HARNESS_ALIASES:
        return HARNESS_ALIASES[cleaned]
    return re.sub(r"[^0-9a-z_-]+", "_", cleaned).strip("_-") or None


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
    found: str | None = None
    for match in _HOST_IN_PATH_RE.finditer(text):
        candidate = match.group(1) or match.group(2)
        if not candidate:
            continue
        low = candidate.lower()
        if lookup:
            if low in lookup:
                found = lookup[low]
        else:
            found = candidate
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

    candidate = max(
        copies,
        key=lambda item: (
            len(item["records"]),
            1 if _is_paginated_codex(item["records"], item.get("harness")) else 0,
            str(item["source"]),
        ),
    )
    cand_records = list(candidate["records"])
    cand_id = (
        candidate.get("uid"),
        candidate.get("harness"),
        candidate.get("parent_uid"),
        bool(candidate.get("subagent")),
    )
    cand_hash = candidate.get("content_hash")

    results: list[dict[str, Any]] = []
    conflict = False
    for item in copies:
        other = list(item["records"])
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
        elif item["source"] == candidate["source"]:
            relation = "canonical"
        elif cand_hash and item.get("content_hash") == cand_hash:
            relation = "identical"
        elif other == cand_records:
            relation = "same_records"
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
    """Reconstruct canonical LD 0.4.0 session fields from existing state + all observations.

    Rules preserved from SessionManager's Registry:
      - Trust-ordered ownership (`sd_agents` > `hook` > `api` > `files`/`index` > `timeline` > `textlake` > `sessioner` > `everything` > `openviking`).
      - Span widens to `[min(valid_starts), max(valid_ends)]` inside `[2023-01-01, now + 1d]`.
      - Counts (`turns`, `messages`, `human`) take the largest value reported across copies.
      - `topic` takes the longest non-empty human prompt; human-edited `display_name` is preserved.
      - `models`, `aliases`, `hosts`, `stores`, `source_roots` are unions.
      - `host` is path-origin host if confirmed, else the unanimous single host, else None when stores disagree.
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
    hosts: set[str] = {str(h) for h in (old_meta.get("hosts") or ()) if h}
    if old_data.get("host"):
        hosts.add(str(old_data["host"]))
    stores: list[str] = [str(s) for s in (old_meta.get("stores") or ()) if s]
    source_roots: set[str] = {str(r) for r in (old_data.get("source_roots") or ()) if r}
    if old_data.get("source_root"):
        source_roots.add(str(old_data["source_root"]))

    written_on: str | None = None
    canonical_source: str | None = old_data.get("canonical_source")
    copy_status: str | None = old_data.get("copy_status")
    has_conflict = copy_status == "conflict"
    has_transcript = False

    starts: list[datetime] = []
    ends: list[datetime] = []
    for k, bucket in (("span_start", starts), ("span_end", ends)):
        dt = valid_session_time(existing.get(k), now=now)
        if dt is not None:
            bucket.append(dt)

    # First pass: collect known hosts across observations so path extraction only confirms known hosts.
    host_lookup: dict[str, str] = {}
    if isinstance(known_hosts, Mapping):
        host_lookup.update({k.lower(): v for k, v in known_hosts.items()})
    else:
        for h in known_hosts:
            if str(h).strip():
                host_lookup[str(h).strip().lower()] = str(h).strip()
    for h in hosts:
        host_lookup[h.lower()] = h
    for obs in ordered:
        for h in [obs.get("host"), *(obs.get("hosts") or ())]:
            if h and str(h).strip():
                hs = str(h).strip()
                host_lookup[hs.lower()] = hs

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

        if obs.get("host") and str(obs["host"]).strip():
            hosts.add(str(obs["host"]).strip())
        for h in obs.get("hosts") or ():
            if h and str(h).strip():
                hosts.add(str(h).strip())
        path_host = host_from_path(addr, host_lookup)
        if path_host:
            hosts.add(path_host)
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
        elif rel in ("identical", "same_records", "prefix", "native_format_conversion"):
            has_transcript = True

    span_start = min(starts) if starts else None
    span_end = max(ends) if ends else None
    if span_start and span_end and span_end < span_start:
        span_end = span_start

    resolved_host = written_on or (next(iter(hosts)) if len(hosts) == 1 else None)
    if resolved_host:
        hosts.add(resolved_host)

    if has_conflict:
        resolved_copy_status = "conflict"
    elif has_transcript or canonical_source:
        resolved_copy_status = "ready"
    else:
        resolved_copy_status = "metadata_only"

    # Preserve human-edited display_name if set outside automated derivation.
    had_name = old_meta.get("display_name")
    old_named = old_meta.get("named")
    is_human_name = bool(
        existing
        and had_name
        and had_name not in (uid, old_named, old_data.get("topic"), first_line(old_data.get("title")))
    )
    derived_name = first_line(title) or first_line(topic) or uid
    display_name = str(had_name) if is_human_name else derived_name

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
        "reconstructed_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
    }
    if harness:
        meta["harness"] = harness
    if parent_uid:
        meta["parent_uid"] = parent_uid
    if aliases:
        meta["aliases"] = sorted(aliases)
    if hosts:
        meta["hosts"] = sorted(hosts)
    if not is_human_name:
        meta["named"] = display_name

    return {
        "uid": uid,
        "harness": harness,
        "parent_uid": parent_uid,
        "subagent": subagent,
        "span_start": span_start,
        "span_end": span_end,
        "data": strip_nul(data),
        "meta": strip_nul(meta),
    }
