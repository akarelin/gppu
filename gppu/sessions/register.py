"""Metadata-only Session UID & Multi-Copy Registration Engine for Linked Data 0.4.1 (`d26.sessions`).

Registers every discovered session UID and every copy descriptor (`meta.files[copy_key]`, `meta.copies`,
and `sessions.links` `type='source_file'`) across Alex's 9 active formats WITHOUT writing any rows to
`sessions.messages` and WITHOUT overwriting `READ_ONLY`, `DELETED`/`rejected`, or existing `canonical_source`.

Supported collectors:
- ChatGPT & Claude.ai privacy export JSONs (loose files, `.zip` streamed in-memory, `.tar*` streamed, `.rar` selective)
- Google Takeout Gemini Apps (`Takeout/My Activity/Gemini Apps/MyActivity.{json,html}`)
- Native harness transcripts (`.jsonl` and zstd-compressed `.jsonl.zst` / `*_Conflict.zst` / `*.jsonl.deleted.*.zst`)
- Multi-harness archive member headers (`.zip`, `.rar`, `.tar*`, zero extraction for UUID-named `.jsonl`/`.jsonl.zst`)
- Hermes SQLite (`~/.hermes/state.db`) and OpenClaw SQLite (`~/.openclaw/agents/*/agent/openclaw-agent.sqlite`)
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import posixpath
import re
import socket
import sqlite3
import tarfile
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core import Flags, READ_ONLY, Shard, ShardUUID, Span, Status
from ..fs.archives import (
    DEFAULT_MAX_MEMBERS,
    detect_archive_format,
    is_offline_placeholder,
    list_archive,
)
from ..fs.handlers import (
    CODEX_INSTRUCTIONS,
    SNIFF,
    ExportHandler,
    SessionHandler,
    is_non_session_jsonl,
    is_session_jsonl_name,
)
from .archives import (
    ARCHIVE_NOISE_PATTERNS,
    EXPORT_JSON_RE,
    TAKEOUT_GEMINI_RE,
    _build_archive_prefix_map,
    _extract_uid_hint,
    _file_uri_to_local_disk_path,
    _infer_harness_from_member_path,
    classify_archive_member,
    is_probable_llm_archive_uri,
    normalize_archive_uri,
    resolve_archive_uri_to_local_path,
    staged_archive_members,
)
from .registry import (
    CONFLICT_DATA_ARCHIVE_SUFFIX_SQL,
    CONFLICT_FLAGS_SQL,
    CONFLICT_META_SQL,
    RETIRED_OR_ARCHIVED_CONFLICT_SQL,
    cwd_from_path,
    enforce_retired_session_fields,
    first_line,
    is_retired_session_title,
    normalize_harness,
    normalize_session_uid,
    parse_session_file,
    reconstruct_session,
    strip_nul,
    valid_session_time,
)

EXCLUDED_WALK_DIRS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "claude.not",
    "chatgpt.md",
    "claude.md",
    "sessions-samples",
    ".synologyworkingdirectory",
    "backups",
    "tool-results",
    "steps",
    "tasks",
    "scratch",
})

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_FAST_TS_BYTES_RE = re.compile(rb'"(?:timestamp|created_at|ts)"\s*:\s*"([^"]{10,40})"')
_INTERESTING_LINE_MARKERS = (
    b'"custom-title"',
    b'"ai-title"',
    b'"agent-name"',
    b'"session_meta"',
    b'"turn_context"',
    b'"USER_INPUT"',
    b'"PLANNER_RESPONSE"',
    b'"$set"',
    b'"sessionId"',
    b'"agentId"',
    b'"modelId"',
)


def _fast_scan_jsonl_copy(
    args: tuple[str, str, str, Sequence[tuple[str, str]] | None],
) -> dict[str, Any] | None:
    """Fast streaming metadata-only scanner for one `.jsonl` or `.jsonl.zst` session file (zero Record allocation)."""
    fp_str, source_label, sr_label, synced_rules = args
    fp = Path(fp_str)
    name = fp.name
    low = name.casefold()
    try:
        st = fp.stat()
        fsize = int(st.st_size)
        if fsize <= 0:
            return None
    except OSError:
        return None

    is_zst = low.endswith(".zst")
    sample: list[dict[str, Any]] = []
    harness: str | None = None
    line_count = 0
    turns = 0
    uid: str | None = None
    parent_uid: str | None = None
    subagent = False
    has_mainline = False
    has_sidechain = False
    title: str | None = None
    topic: str | None = None
    cwd: str | None = None
    models: set[str] = set()
    min_ts: datetime | None = None
    max_ts: datetime | None = None

    def _note_ts(val: Any) -> None:
        nonlocal min_ts, max_ts
        vt = valid_session_time(val)
        if vt is not None:
            if min_ts is None or vt < min_ts:
                min_ts = vt
            if max_ts is None or vt > max_ts:
                max_ts = vt

    def _process_obj(obj: Mapping[str, Any], h: str) -> None:
        nonlocal turns, uid, parent_uid, subagent, has_mainline, has_sidechain, title, topic, cwd
        if obj.get("isSidechain") is False:
            has_mainline = True
        elif obj.get("isSidechain") is True:
            has_sidechain = True

        for tk in ("timestamp", "ts", "started_at", "session_start", "created_at", "startTime", "lastUpdated"):
            if tk in obj:
                _note_ts(obj.get(tk))

        if h == "cc":
            t = obj.get("type")
            if t == "custom-title" and obj.get("customTitle"):
                title = first_line(str(obj["customTitle"])) or title
            elif t == "ai-title" and obj.get("aiTitle"):
                title = first_line(str(obj["aiTitle"])) or title
            elif t == "agent-name" and obj.get("agentName"):
                title = first_line(str(obj["agentName"])) or title
            if obj.get("agentId"):
                uid = str(obj["agentId"])
                if obj.get("sessionId"):
                    parent_uid = str(obj["sessionId"])
                subagent = True
            elif not uid and obj.get("sessionId"):
                uid = str(obj["sessionId"])
            if not cwd and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
                cwd = obj["cwd"].strip()
            if t in ("user", "assistant"):
                body = obj.get("message")
                if isinstance(body, Mapping):
                    m = body.get("model")
                    if isinstance(m, str) and m.strip():
                        models.add(m.strip())
                    turns += 1
                    if t == "user" and not topic and not obj.get("isMeta"):
                        txt = SessionHandler._text_of(body.get("content"), ("text",))
                        fl = first_line(txt)
                        if fl and not fl.startswith("<"):
                            topic = fl
        elif h == "cx":
            t = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), Mapping) else {}
            if t == "session_meta":
                if not uid:
                    uid = str(payload.get("id") or payload.get("session_id") or "").strip() or None
                if not cwd and isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                    cwd = payload["cwd"].strip()
                if not parent_uid:
                    src_p = payload.get("source")
                    if isinstance(src_p, Mapping):
                        sa = src_p.get("subagent")
                        if isinstance(sa, Mapping):
                            ts_spawn = sa.get("thread_spawn")
                            if isinstance(ts_spawn, Mapping) and ts_spawn.get("parent_thread_id"):
                                parent_uid = str(ts_spawn["parent_thread_id"])
                                subagent = True
                _note_ts(payload.get("timestamp"))
            elif t == "turn_context":
                m = payload.get("model")
                if isinstance(m, str) and m.strip():
                    models.add(m.strip())
            elif t == "response_item" and payload.get("type") == "message":
                role = payload.get("role")
                if role in ("user", "assistant"):
                    turns += 1
                    if role == "user" and not topic:
                        txt = SessionHandler._text_of(payload.get("content"), ("text", "input_text"))
                        if txt and not txt.startswith(CODEX_INSTRUCTIONS):
                            fl = first_line(txt)
                            if fl and not fl.startswith("<"):
                                topic = fl
            elif t == "event_msg" and payload.get("type") in ("user_message", "agent_message"):
                if not topic and payload.get("type") == "user_message" and isinstance(payload.get("message"), str):
                    fl = first_line(payload["message"])
                    if fl and not fl.startswith("<"):
                        topic = fl
        elif h == "agy":
            t = obj.get("type")
            if t in ("USER_INPUT", "PLANNER_RESPONSE"):
                turns += 1
                if t == "USER_INPUT" and not topic:
                    topic = first_line(SessionHandler._text_of(obj.get("content"))) or None
        elif h == "gemini":
            if not uid and isinstance(obj.get("sessionId"), str) and isinstance(obj.get("startTime"), str):
                uid = f"{obj['sessionId']}/{obj['startTime']}"
            changed = obj.get("$set")
            if isinstance(changed, Mapping):
                for b in changed.get("messages") or ():
                    if isinstance(b, Mapping):
                        turns += 1
                        _note_ts(b.get("timestamp"))
                        if not topic and str(b.get("type") or "").lower() in ("user", "human"):
                            topic = first_line(SessionHandler._gemini_text(b.get("content"))) or None
        elif h == "hermes":
            role = obj.get("role")
            if role == "session_meta":
                if not uid and obj.get("session_id"):
                    uid = str(obj["session_id"]).strip()
                if not title and obj.get("title"):
                    title = first_line(str(obj["title"])) or None
                if not cwd and obj.get("cwd"):
                    cwd = str(obj["cwd"]).strip()
                if obj.get("model"):
                    models.add(str(obj["model"]).strip())
            elif role in ("user", "assistant"):
                turns += 1
                if role == "user" and not topic:
                    topic = first_line(SessionHandler._text_of(obj.get("content"))) or None
        elif h == "openclaw":
            if not uid:
                for k in ("id", "session_id"):
                    if isinstance(obj.get(k), str) and obj[k].strip():
                        uid = obj[k].strip()
                        break
            if isinstance(obj.get("modelId"), str) and obj["modelId"].strip():
                models.add(obj["modelId"].strip())
            body = obj.get("message")
            if isinstance(body, Mapping):
                if body.get("role") in ("user", "assistant"):
                    turns += 1
                    if body.get("role") == "user" and not topic:
                        topic = first_line(SessionHandler._text_of(body.get("content"))) or None
                if isinstance(body.get("model"), str) and body["model"].strip():
                    models.add(body["model"].strip())

    try:
        with SessionHandler.open_binary(fp) as stream:
            for raw in stream:
                stripped = raw.strip()
                if not stripped:
                    continue
                line_count += 1
                if harness is None:
                    try:
                        val = json.loads(stripped.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(val, dict):
                        continue
                    sample.append(val)
                    if len(sample) >= SNIFF:
                        harness = normalize_harness(SessionHandler._harness(tuple(sample)))
                        if harness is None:
                            return None
                        for s_obj in sample:
                            _process_obj(s_obj, harness)
                        sample.clear()
                    continue

                # Fast path for huge tool_result / binary dump lines (> 64 KB): extract timestamp only.
                if len(stripped) > 65536 and not any(m in stripped for m in _INTERESTING_LINE_MARKERS):
                    m_ts = _FAST_TS_BYTES_RE.search(stripped[:2048])
                    if m_ts:
                        _note_ts(m_ts.group(1).decode("ascii", errors="ignore"))
                    if b'"type":"user"' in stripped[:256] or b'"type":"assistant"' in stripped[:256]:
                        turns += 1
                    continue

                try:
                    val = json.loads(stripped.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(val, dict):
                    _process_obj(val, harness)
    except Exception:
        return None

    if harness is None and sample:
        harness = normalize_harness(SessionHandler._harness(tuple(sample)))
        if harness is None:
            return None
        for s_obj in sample:
            _process_obj(s_obj, harness)

    if not harness:
        return None

    if not uid:
        # Fallback to canonical path UID (e.g. Agy brain/<uuid>/..., OpenClaw <uuid>.jsonl, Codex filename)
        uid_fn = SessionHandler.UID.get(harness)
        if uid_fn:
            try:
                uid = getattr(SessionHandler, uid_fn)(tuple(sample), fp)
            except Exception:
                uid = None
        if not uid:
            m_u = re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", str(fp), re.I)
            if m_u:
                uid = m_u[-1].lower()
    if not uid:
        return None

    canon_uri = _canonical_copy_uri(fp, synced_rules=synced_rules)
    eff_source = f"{source_label}_zst" if is_zst else source_label
    return {
        "uid": uid,
        "harness": harness,
        "parent_uid": parent_uid,
        "subagent": subagent or bool(parent_uid),
        "sidechain_only": has_sidechain and not has_mainline,
        "copy_key": canon_uri,
        "address": canon_uri,
        "source": eff_source,
        "source_root": sr_label,
        "file_size": fsize,
        "lines": line_count,
        "turns": turns,
        "messages": turns,
        "began_at": min_ts,
        "ended_at": max_ts,
        "title": title,
        "topic": topic,
        "cwd": cwd or cwd_from_path(str(fp)),
        "models": sorted(models),
        "compressed": "zst" if is_zst else None,
        "relation": "copy",
    }


_METADATA_ONLY_SOURCES: frozenset[str] = frozenset({
    "fs_metadata",
    "fs_archive_member",
    "archive_header",
})

_ACTIVE_SESSION_PATH_MARKERS: tuple[str, ...] = (
    "/sd.agents/",
    "/dotclaude/",
    "/dotcodex/",
    "/dotagy/",
    "/.claude/",
    "/.codex/",
    "/.hermes/",
    "/.openclaw/",
    "/.gemini/",
    "/sessions/",
)


def load_synced_location_rules(d26_pg_url: str | None = None) -> list[tuple[str, str]]:
    """Load `(local_uri, remote_uri)` canonical-tying rules sorted longest `local_uri` first.

    Combines live `d26.fs.links` (`type = 'synced_to'`) joined to `d26.fs.locations` (when `d26_pg_url`
    is provided) with declared `RAN/_config/services/dagster.yaml` (`fs.synced_locations`,
    `fs.synology_drive.synced_locations`, and `fs.local_roots[*].synced_to_uri`).
    """
    from .. import glob as gppu_glob

    rules: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(local_u: Any, remote_u: Any) -> None:
        lu = str(local_u or "").strip().rstrip("/")
        ru = str(remote_u or "").strip().rstrip("/")
        if not lu or not ru or lu.casefold() == ru.casefold():
            return
        key = (lu.casefold(), ru.casefold())
        if key not in seen:
            seen.add(key)
            rules.append((lu, ru))

    if d26_pg_url:
        import psycopg2

        with psycopg2.connect(d26_pg_url) as con:
            with con.cursor() as cur:
                cur.execute(
                    """
                    SELECT fl.meta->>'uri', tl.meta->>'uri'
                    FROM ONLY fs.links l
                    JOIN ONLY fs.locations fl ON fl.id = l.from_id
                    JOIN ONLY fs.locations tl ON tl.id = l.to_id
                    WHERE l.type = 'synced_to'
                      AND (coalesce(l.flags, 0) & 20) = 0
                      AND (coalesce(fl.flags, 0) & 20) = 0
                      AND (coalesce(tl.flags, 0) & 20) = 0
                      AND fl.meta->>'uri' IS NOT NULL
                      AND tl.meta->>'uri' IS NOT NULL
                    """
                )
                for lu, ru in cur.fetchall():
                    _add(lu, ru)

    try:
        dag = gppu_glob("dagster") or {}
    except Exception:
        dag = {}
    fs_node = dag.get("fs") if isinstance(dag, Mapping) else None
    if isinstance(fs_node, Mapping):
        for entry in fs_node.get("local_roots") or ():
            if isinstance(entry, Mapping):
                _add(entry.get("uri"), entry.get("synced_to_uri"))
        for entry in fs_node.get("synced_locations") or ():
            if isinstance(entry, Mapping):
                _add(entry.get("local_uri"), entry.get("remote_uri"))
        sd_node = fs_node.get("synology_drive")
        if isinstance(sd_node, Mapping):
            for entry in sd_node.get("synced_locations") or ():
                if isinstance(entry, Mapping):
                    _add(entry.get("local_uri"), entry.get("remote_uri"))

    rules.sort(key=lambda pair: len(pair[0]), reverse=True)
    return rules


def resolve_canonical_uri(
    path_or_uri: str | Path,
    synced_rules: Sequence[tuple[str, str]] | None = None,
    *,
    this_host: str | None = None,
) -> str:
    """Map any local synced path or URI to its canonical server URI (`smb://...`, `m365://...`) via `synced_rules`.

    Mirrors `Systems/dagster/fs/publisher.py:_resolve_canonical_uri` and `ld/api/fs_ingest.py:_resolve_synced_location`:
    local synced copies tie to their canonical server URI so logical records stay anchored on the server.
    """
    raw = str(path_or_uri).replace("\\", "/").rstrip("/")
    if not raw:
        return ""
    low = raw.lower()
    if low.startswith("/mnt/s1/"):
        return "smb://s1.karel.in/" + raw[8:].lstrip("/")

    canon, _ = normalize_archive_uri(raw)
    if this_host and canon.lower().startswith("file://"):
        _, _, tail = canon[7:].partition("/")
        if re.match(r"^[A-Za-z]:/", raw) or raw.startswith("/"):
            canon = f"file://{this_host.strip().casefold()}/{tail}"
    canon = canon.rstrip("/")
    canon_low = canon.casefold()

    rules = synced_rules if synced_rules is not None else load_synced_location_rules(None)
    best: tuple[str, str] | None = None
    for loc_u, rem_u in rules:
        loc_clean = loc_u.rstrip("/")
        loc_low = loc_clean.casefold()
        if canon_low == loc_low or canon_low.startswith(loc_low + "/"):
            if best is None or len(loc_clean) > len(best[0]):
                best = (loc_clean, rem_u.rstrip("/"))
    if best is not None:
        loc_clean, rem_clean = best
        suffix = canon[len(loc_clean) :].lstrip("/")
        return f"{rem_clean}/{suffix}" if suffix else rem_clean
    return canon


def _canonical_copy_uri(
    path_or_uri: str | Path,
    synced_rules: Sequence[tuple[str, str]] | None = None,
) -> str:
    """Normalize local/synced/NAS paths to canonical server URI (`smb://...`, `m365://...`) or `file://<host>/...`."""
    return resolve_canonical_uri(path_or_uri, synced_rules=synced_rules)


def resolve_local_copy_for_uri(
    uri: str,
    synced_rules: Sequence[tuple[str, str]] | None = None,
    *,
    this_host: str | None = None,
    locations: Mapping[str, Any] | None = None,
    allow_smb_mounts: bool = False,
    expect_dir: bool = False,
) -> Path | None:
    """Resolve a canonical server/cloud/local URI to a hydrated local copy on THIS host first.

    Mirrors `Systems/dagster/fs/archives.py:_local_path_for_remote_uri`:
    1. Checks `synced_rules` for a local synced copy on `this_host` (`file://<this_host>/...`).
    2. Checks direct `file://<this_host>/...` paths on `this_host`.
    3. Never touches SMB mounts (`/mnt/S1/...`, `//s1/...`) unless `allow_smb_mounts=True`.
    4. Never hydrates Windows offline placeholders (`is_offline_placeholder`).
    """
    if not uri:
        return None
    here = (this_host or socket.gethostname().split(".")[0]).casefold()
    canon, _ = normalize_archive_uri(uri)
    canon = canon.rstrip("/")
    canon_low = canon.casefold()
    rules = synced_rules if synced_rules is not None else load_synced_location_rules(None)

    def _valid_local(cand: Path) -> bool:
        if expect_dir:
            return cand.is_dir()
        return cand.is_file() and not is_offline_placeholder(cand)

    # 1. Longest matching remote_uri in synced_rules whose local_uri lives on this_host
    best_match: tuple[int, str, str] | None = None
    for loc_u, rem_u in rules:
        local_disk = _file_uri_to_local_disk_path(loc_u, here)
        if not local_disk:
            continue
        rem_clean = rem_u.rstrip("/")
        rem_low = rem_clean.casefold()
        candidates_rem = [rem_low]
        if rem_low.startswith("smb://s1.karel.in/"):
            candidates_rem.append("smb://s1/" + rem_low[len("smb://s1.karel.in/"):])
        for pref in candidates_rem:
            if canon_low == pref or canon_low.startswith(pref + "/"):
                if best_match is None or len(pref) > best_match[0]:
                    suffix = canon[len(pref) :].lstrip("/")
                    best_match = (len(pref), local_disk, suffix)

    if best_match is not None:
        _, local_disk, suffix = best_match
        cand = Path(local_disk) / Path(suffix) if suffix else Path(local_disk)
        if _valid_local(cand):
            return cand

    # 2. Direct local file://<this_host>/... URI
    direct_disk = _file_uri_to_local_disk_path(canon, here)
    if direct_disk:
        cand = Path(direct_disk)
        if _valid_local(cand):
            return cand

    # 3. Direct local filesystem path if not an SMB mount (unless explicitly allowed)
    if "://" not in uri:
        p = Path(uri)
        low_u = uri.replace("\\", "/").lower()
        is_smb = low_u.startswith(("//", "/mnt/s1", "/mnt/s9", "/volumes/s1", "/volumes/s9"))
        if (allow_smb_mounts or not is_smb) and _valid_local(p):
            return p

    # 4. Explicit SMB fallback only when allow_smb_mounts=True
    if allow_smb_mounts and not expect_dir:
        pmap = _build_archive_prefix_map(
            locations,
            synced_rules=rules,
            this_host=here,
            allow_smb_mounts=True,
        )
        return resolve_archive_uri_to_local_path(canon, pmap, this_host=here)
    return None


def _to_iso_utc(dt: datetime | None) -> str | None:
    vt = valid_session_time(dt)
    return vt.astimezone(UTC).isoformat() if vt is not None else None


def _to_span_str(start: datetime | None, end: datetime | None) -> str | None:
    s = valid_session_time(start)
    e = valid_session_time(end)
    if s is not None and e is not None:
        return Span(s, max(s, e)).to_tstzrange()
    if s is not None:
        return Span(ts=s).to_tstzrange()
    if e is not None:
        return Span(ts=e).to_tstzrange()
    return None


def _json_dumps(obj: Any) -> str:
    return json.dumps(strip_nul(obj), ensure_ascii=False)


def _no_nul(value: str | None) -> str | None:
    return value.replace("\x00", "") if value is not None else None


def _is_rejected(status: str | None, flags: int | None) -> bool:
    return status == "rejected" or bool((flags or 0) & int(Flags.DELETED))


def _chatgpt_conv_metrics(conv: Mapping[str, Any]) -> tuple[int, int, list[str], datetime | None, datetime | None]:
    """Fast metadata extraction for one ChatGPT conversation dict: (messages, turns, models, start, end)."""
    mapping = conv.get("mapping")
    msg_count = 0
    turn_count = 0
    models: set[str] = set()
    times: list[datetime] = []

    for tk in ("create_time", "update_time"):
        vt = valid_session_time(conv.get(tk))
        if vt is not None:
            times.append(vt)
    if isinstance(conv.get("default_model_slug"), str) and conv["default_model_slug"].strip():
        models.add(conv["default_model_slug"].strip())

    if isinstance(mapping, Mapping):
        for node in mapping.values():
            if not isinstance(node, Mapping):
                continue
            msg = node.get("message")
            if not isinstance(msg, Mapping):
                continue
            author = msg.get("author")
            role = str(author.get("role") or "").lower() if isinstance(author, Mapping) else ""
            if role in ("user", "assistant", "tool"):
                content = msg.get("content")
                has_content = False
                if isinstance(content, Mapping):
                    parts = content.get("parts")
                    if isinstance(parts, list):
                        has_content = any(bool(p) for p in parts)
                    elif content.get("text"):
                        has_content = True
                elif content:
                    has_content = True
                if has_content:
                    msg_count += 1
                    if role in ("user", "assistant"):
                        turn_count += 1
            meta = msg.get("metadata")
            if isinstance(meta, Mapping):
                mslug = meta.get("model_slug") or meta.get("default_model_slug")
                if isinstance(mslug, str) and mslug.strip():
                    models.add(mslug.strip())
            vt = valid_session_time(msg.get("create_time"))
            if vt is not None:
                times.append(vt)

    return msg_count, turn_count, sorted(models), (min(times) if times else None), (max(times) if times else None)


def _claude_conv_metrics(conv: Mapping[str, Any]) -> tuple[int, int, list[str], datetime | None, datetime | None]:
    """Fast metadata extraction for one Claude.ai conversation dict: (messages, turns, models, start, end)."""
    msgs = conv.get("chat_messages")
    msg_count = 0
    turn_count = 0
    models: set[str] = set()
    times: list[datetime] = []

    for tk in ("created_at", "updated_at"):
        vt = valid_session_time(conv.get(tk))
        if vt is not None:
            times.append(vt)
    if isinstance(conv.get("model"), str) and conv["model"].strip():
        models.add(conv["model"].strip())

    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, Mapping):
                continue
            msg_count += 1
            sender = str(m.get("sender") or "").lower()
            if sender in ("human", "assistant", "user"):
                turn_count += 1
            for tk in ("created_at", "updated_at"):
                vt = valid_session_time(m.get(tk))
                if vt is not None:
                    times.append(vt)
            if isinstance(m.get("model"), str) and m["model"].strip():
                models.add(m["model"].strip())

    return msg_count, turn_count, sorted(models), (min(times) if times else None), (max(times) if times else None)


def collect_export_json_bytes(
    raw_bytes: bytes,
    *,
    copy_key: str,
    source_label: str,
    file_size: int | None = None,
    archive_uri: str | None = None,
    member_path: str | None = None,
    archive_mtime: datetime | None = None,
    source_root: str | None = None,
) -> list[dict[str, Any]]:
    """Extract metadata-only copy observations from raw ChatGPT or Claude.ai `conversations*.json` bytes."""
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"), strict=False)
    except ValueError:
        return []
    if not isinstance(data, list) or not data:
        return []

    first = next((x for x in data if isinstance(x, Mapping)), None)
    if first is None:
        return []

    harness: str | None = None
    if isinstance(first.get("mapping"), Mapping) and isinstance(first.get("current_node"), str):
        harness = "chatgpt"
    elif isinstance(first.get("chat_messages"), list) and isinstance(first.get("uuid"), str):
        harness = "claude_ai"
    else:
        return []

    out: list[dict[str, Any]] = []
    arc_mtime_iso = _to_iso_utc(archive_mtime)
    eff_source = f"{harness}_export" if source_label == "auto" else source_label
    id_keys = ExportHandler.IDS["chatgpt" if harness == "chatgpt" else "claude"]

    for conv in data:
        if not isinstance(conv, Mapping):
            continue
        raw_uid = next((str(conv[k]).strip() for k in id_keys if isinstance(conv.get(k), str) and conv[k].strip()), None)
        if not raw_uid:
            continue
        if harness == "chatgpt":
            msg_cnt, turn_cnt, models, span_s, span_e = _chatgpt_conv_metrics(conv)
        else:
            msg_cnt, turn_cnt, models, span_s, span_e = _claude_conv_metrics(conv)
        title = _no_nul(first_line(str(conv.get("title") or conv.get("name") or ""))) or None
        out.append({
            "uid": raw_uid,
            "harness": harness,
            "parent_uid": None,
            "subagent": False,
            "copy_key": copy_key,
            "address": copy_key,
            "source": eff_source,
            "source_root": source_root,
            "archive_uri": archive_uri,
            "member_path": member_path,
            "archive_mtime": arc_mtime_iso,
            "file_size": int(file_size) if file_size is not None else len(raw_bytes),
            "lines": msg_cnt,
            "messages": msg_cnt,
            "turns": turn_cnt,
            "began_at": span_s,
            "ended_at": span_e,
            "title": title,
            "topic": title,
            "models": models,
            "relation": "copy",
        })
    return out


def collect_gemini_takeout_bytes(
    raw_bytes: bytes,
    *,
    copy_key: str,
    member_path: str = "",
    file_size: int | None = None,
    archive_uri: str | None = None,
    archive_mtime: datetime | None = None,
    source_root: str | None = None,
) -> list[dict[str, Any]]:
    """Extract metadata-only observations from Google Takeout `My Activity/Gemini Apps/MyActivity.{json,html}`."""
    low = member_path.lower() or copy_key.lower()
    arc_mtime_iso = _to_iso_utc(archive_mtime)
    out: list[dict[str, Any]] = []

    if low.endswith(".json"):
        try:
            items = json.loads(raw_bytes.decode("utf-8", errors="replace"), strict=False)
        except ValueError:
            return []
        if not isinstance(items, list):
            return []
        # Group Takeout Gemini activity items by day or explicit conversation URL if present.
        for item in items:
            if not isinstance(item, Mapping):
                continue
            ts = valid_session_time(item.get("time"))
            title_raw = str(item.get("title") or "").strip()
            if title_raw.lower().startswith("prompted "):
                title_raw = title_raw[9:].strip()
            url = str(item.get("titleUrl") or "").strip()
            sig_src = url or f"{item.get('time') or ''}|{title_raw[:160]}"
            uid = "gemini-takeout-" + hashlib.sha256(sig_src.encode("utf-8", errors="replace")).hexdigest()[:16]
            title = _no_nul(first_line(title_raw)) or uid
            out.append({
                "uid": uid,
                "harness": "gemini",
                "parent_uid": None,
                "subagent": False,
                "copy_key": f"{copy_key}#{uid}",
                "address": copy_key,
                "source": "gemini_takeout",
                "source_root": source_root,
                "archive_uri": archive_uri,
                "member_path": member_path or None,
                "archive_mtime": arc_mtime_iso,
                "file_size": int(file_size) if file_size is not None else len(raw_bytes),
                "lines": 2,
                "messages": 2,
                "turns": 1,
                "began_at": ts,
                "ended_at": ts,
                "title": title,
                "topic": title,
                "models": [],
                "relation": "copy",
            })
        return out

    if low.endswith(".html"):
        text = raw_bytes.decode("utf-8", errors="replace")
        # Extract Google Takeout outer-cell blocks minimally for prompt title + timestamp.
        blocks = text.split('<div class="outer-cell')
        for blk in blocks[1:]:
            plain = _HTML_TAG_RE.sub("\n", blk)
            lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
            prompt_line = next((ln for ln in lines if ln.lower().startswith("prompted ")), None)
            if not prompt_line:
                continue
            title_raw = prompt_line[9:].strip()
            uid = "gemini-takeout-" + hashlib.sha256(
                "|".join(lines[:4]).encode("utf-8", errors="replace")
            ).hexdigest()[:16]
            title = _no_nul(first_line(title_raw)) or uid
            out.append({
                "uid": uid,
                "harness": "gemini",
                "parent_uid": None,
                "subagent": False,
                "copy_key": f"{copy_key}#{uid}",
                "address": copy_key,
                "source": "gemini_takeout",
                "source_root": source_root,
                "archive_uri": archive_uri,
                "member_path": member_path or None,
                "archive_mtime": arc_mtime_iso,
                "file_size": int(file_size) if file_size is not None else len(raw_bytes),
                "lines": 2,
                "messages": 2,
                "turns": 1,
                "began_at": archive_mtime,
                "ended_at": archive_mtime,
                "title": title,
                "topic": title,
                "models": [],
                "relation": "copy",
            })
    return out


def collect_archive_uid_copies(
    archive_path: str | Path,
    *,
    archive_uri: str | None = None,
    synced_rules: Sequence[tuple[str, str]] | None = None,
    parse_jsonl_members: bool = False,
    max_members: int = DEFAULT_MAX_MEMBERS,
    log=print,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Collect metadata-only session UID + copy observations from a `.zip`, `.rar`, or `.tar*` archive.

    - For `.zip` and `.tar*`: streams `conversations*.json` and Takeout Gemini files directly in memory
      (zero disk extraction!).
    - For `.rar`: selectively extracts ONLY `conversations*.json` members into `C:\\.cache` / `~/.cache`
      and immediately cleans up.
    - For `.jsonl` / `.jsonl.zst` archive members: registers UUID-named members directly from archive headers
      with zero extraction (unless `parse_jsonl_members=True`).
    """
    p = Path(archive_path)
    fmt = detect_archive_format(p.name)
    if fmt is None or not p.is_file():
        return [], {"archive": str(p), "error": "unsupported_or_missing"}

    st = p.stat()
    arc_mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC)
    eff_uri = _canonical_copy_uri(archive_uri or str(p), synced_rules=synced_rules)
    arc_label = f"archive/{p.name}"

    observations: list[dict[str, Any]] = []
    stats: dict[str, Any] = {
        "archive_uri": eff_uri,
        "format": fmt,
        "size": int(st.st_size),
        "export_members": 0,
        "jsonl_members": 0,
        "takeout_members": 0,
        "observations": 0,
        "errors": [],
    }

    if fmt == "zip":
        try:
            with zipfile.ZipFile(p, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir() or info.file_size <= 0:
                        continue
                    mp = info.filename.replace("\\", "/").lstrip("/")
                    classified = classify_archive_member(mp, archive_name=p.name)
                    if classified is None:
                        continue
                    mkind, h_hint, u_hint = classified
                    member_key = f"{eff_uri}!{mp}"
                    try:
                        m_dt = datetime(*info.date_time, tzinfo=UTC)
                    except ValueError:
                        m_dt = arc_mtime
                    if mkind == "export_json":
                        stats["export_members"] += 1
                        try:
                            raw = zf.read(info)
                            observations.extend(
                                collect_export_json_bytes(
                                    raw,
                                    copy_key=member_key,
                                    source_label="auto",
                                    file_size=int(info.file_size),
                                    archive_uri=eff_uri,
                                    member_path=mp,
                                    archive_mtime=arc_mtime,
                                    source_root=arc_label,
                                )
                            )
                        except Exception as exc:
                            stats["errors"].append(f"{mp}: {exc}")
                    elif mkind == "gemini_takeout":
                        stats["takeout_members"] += 1
                        try:
                            raw = zf.read(info)
                            observations.extend(
                                collect_gemini_takeout_bytes(
                                    raw,
                                    copy_key=member_key,
                                    member_path=mp,
                                    file_size=int(info.file_size),
                                    archive_uri=eff_uri,
                                    archive_mtime=arc_mtime,
                                    source_root=arc_label,
                                )
                            )
                        except Exception as exc:
                            stats["errors"].append(f"{mp}: {exc}")
                    elif mkind in ("jsonl", "hermes_json") and u_hint:
                        stats["jsonl_members"] += 1
                        observations.append({
                            "uid": u_hint,
                            "harness": h_hint,
                            "parent_uid": None,
                            "subagent": False,
                            "copy_key": member_key,
                            "address": member_key,
                            "source": "archive_header",
                            "source_root": arc_label,
                            "archive_uri": eff_uri,
                            "member_path": mp,
                            "archive_mtime": _to_iso_utc(arc_mtime),
                            "file_size": int(info.file_size),
                            "began_at": m_dt,
                            "ended_at": m_dt,
                            "compressed": "zst" if mp.lower().endswith(".zst") else None,
                            "relation": "archive",
                        })
        except Exception as exc:
            stats["errors"].append(str(exc))

    elif fmt in ("tar", "tar_gz", "tar_bz2", "tar_xz"):
        mode_map = {"tar": "r:", "tar_gz": "r:gz", "tar_bz2": "r:bz2", "tar_xz": "r:xz"}
        try:
            with tarfile.open(p, mode_map[fmt]) as tf:
                for ti in tf:
                    if not ti.isfile() or ti.size <= 0:
                        continue
                    mp = ti.name.replace("\\", "/").lstrip("./").lstrip("/")
                    classified = classify_archive_member(mp, archive_name=p.name)
                    if classified is None:
                        continue
                    mkind, h_hint, u_hint = classified
                    member_key = f"{eff_uri}!{mp}"
                    m_dt = datetime.fromtimestamp(ti.mtime, tz=UTC) if ti.mtime else arc_mtime
                    if mkind == "export_json":
                        stats["export_members"] += 1
                        src = tf.extractfile(ti)
                        if src is not None:
                            try:
                                observations.extend(
                                    collect_export_json_bytes(
                                        src.read(),
                                        copy_key=member_key,
                                        source_label="auto",
                                        file_size=int(ti.size),
                                        archive_uri=eff_uri,
                                        member_path=mp,
                                        archive_mtime=arc_mtime,
                                        source_root=arc_label,
                                    )
                                )
                            except Exception as exc:
                                stats["errors"].append(f"{mp}: {exc}")
                    elif mkind == "gemini_takeout":
                        stats["takeout_members"] += 1
                        src = tf.extractfile(ti)
                        if src is not None:
                            try:
                                observations.extend(
                                    collect_gemini_takeout_bytes(
                                        src.read(),
                                        copy_key=member_key,
                                        member_path=mp,
                                        file_size=int(ti.size),
                                        archive_uri=eff_uri,
                                        archive_mtime=arc_mtime,
                                        source_root=arc_label,
                                    )
                                )
                            except Exception as exc:
                                stats["errors"].append(f"{mp}: {exc}")
                    elif mkind in ("jsonl", "hermes_json") and u_hint:
                        stats["jsonl_members"] += 1
                        observations.append({
                            "uid": u_hint,
                            "harness": h_hint,
                            "parent_uid": None,
                            "subagent": False,
                            "copy_key": member_key,
                            "address": member_key,
                            "source": "archive_header",
                            "source_root": arc_label,
                            "archive_uri": eff_uri,
                            "member_path": mp,
                            "archive_mtime": _to_iso_utc(arc_mtime),
                            "file_size": int(ti.size),
                            "began_at": m_dt,
                            "ended_at": m_dt,
                            "compressed": "zst" if mp.lower().endswith(".zst") else None,
                            "relation": "archive",
                        })
        except Exception as exc:
            stats["errors"].append(str(exc))

    elif fmt == "rar":
        listing = list_archive(p, max_nested_depth=0, max_members=max_members, max_stream_bytes=0)
        if not listing.indexed:
            stats["errors"].append(listing.error or listing.skipped_reason or "rar_list_failed")
            return [], stats
        export_paths: list[tuple[str, int, datetime | None]] = []
        takeout_paths: list[tuple[str, int, datetime | None]] = []
        for m in listing.members:
            if m.is_dir or m.size <= 0 or m.encrypted:
                continue
            mp = m.member_path.replace("\\", "/").lstrip("/")
            classified = classify_archive_member(mp, archive_name=p.name)
            if classified is None:
                continue
            mkind, h_hint, u_hint = classified
            member_key = f"{eff_uri}!{mp}"
            m_dt = m.modified_at
            if m_dt is not None and m_dt.tzinfo is None:
                m_dt = m_dt.replace(tzinfo=UTC)
            if mkind == "export_json":
                stats["export_members"] += 1
                export_paths.append((mp, int(m.size), m_dt))
            elif mkind == "gemini_takeout":
                stats["takeout_members"] += 1
                takeout_paths.append((mp, int(m.size), m_dt))
            elif mkind in ("jsonl", "hermes_json") and u_hint:
                stats["jsonl_members"] += 1
                observations.append({
                    "uid": u_hint,
                    "harness": h_hint,
                    "parent_uid": None,
                    "subagent": False,
                    "copy_key": member_key,
                    "address": member_key,
                    "source": "archive_header",
                    "source_root": arc_label,
                    "archive_uri": eff_uri,
                    "member_path": mp,
                    "archive_mtime": _to_iso_utc(arc_mtime),
                    "file_size": int(m.size),
                    "began_at": m_dt or arc_mtime,
                    "ended_at": m_dt or arc_mtime,
                    "compressed": "zst" if mp.lower().endswith(".zst") else None,
                    "relation": "archive",
                })
        wanted = [mp for mp, _, _ in export_paths] + [mp for mp, _, _ in takeout_paths]
        if wanted:
            try:
                with staged_archive_members(p, wanted) as staged:
                    for mp, sz, _ in export_paths:
                        fp = staged.get(mp)
                        if fp and fp.is_file():
                            observations.extend(
                                collect_export_json_bytes(
                                    fp.read_bytes(),
                                    copy_key=f"{eff_uri}!{mp}",
                                    source_label="auto",
                                    file_size=sz,
                                    archive_uri=eff_uri,
                                    member_path=mp,
                                    archive_mtime=arc_mtime,
                                    source_root=arc_label,
                                )
                            )
                    for mp, sz, _ in takeout_paths:
                        fp = staged.get(mp)
                        if fp and fp.is_file():
                            observations.extend(
                                collect_gemini_takeout_bytes(
                                    fp.read_bytes(),
                                    copy_key=f"{eff_uri}!{mp}",
                                    member_path=mp,
                                    file_size=sz,
                                    archive_uri=eff_uri,
                                    archive_mtime=arc_mtime,
                                    source_root=arc_label,
                                )
                            )
            except Exception as exc:
                stats["errors"].append(str(exc))

    stats["observations"] = len(observations)
    return observations, stats


def load_registered_copy_signatures(d26_pg_url: str) -> tuple[dict[str, int], set[str]]:
    """Load already-registered `(copy_key_lower -> file_size)` and `archive_uri_lower` set from `d26.sessions` (including tombstoned rows so rejected copies are not re-parsed)."""
    import psycopg2

    known_files: dict[str, int] = {}
    known_archives: set[str] = set()
    with psycopg2.connect(d26_pg_url) as con:
        with con.cursor() as cur:
            cur.execute(
                """
                SELECT f.key,
                       coalesce((f.value->>'file_size')::bigint, (f.value->>'bytes')::bigint, -1) AS sz,
                       f.value->>'archive_uri' AS arc_uri
                FROM ONLY sessions.sessions s,
                     LATERAL jsonb_each(coalesce(s.meta->'files', '{}'::jsonb)) AS f(key, value)
                """
            )
            for k, sz, arc_uri in cur.fetchall():
                if k:
                    known_files[str(k).casefold()] = int(sz if sz is not None else -1)
                if arc_uri:
                    known_archives.add(str(arc_uri).rstrip("/").casefold())
    return known_files, known_archives


def collect_local_root_copies(
    root_dir: str | Path,
    *,
    source_label: str = "local_scan",
    source_root_label: str | None = None,
    synced_rules: Sequence[tuple[str, str]] | None = None,
    include_exports: bool = True,
    include_jsonl: bool = True,
    exclude_dirs: frozenset[str] = EXCLUDED_WALK_DIRS,
    known_file_sizes: Mapping[str, int] | None = None,
    max_workers: int | None = None,
    log=print,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Walk a local/mounted folder and collect metadata-only session UID + copy observations.

    Handles plain `.jsonl`, zstd-compressed `.jsonl.zst` (including Synology `*_Conflict.zst` and
    OpenClaw `*.jsonl.deleted.*.zst`), and loose `conversations*.json` (including date-prefixed exports).
    Skips unchanged files already registered in `known_file_sizes` for fast incremental runs.
    """
    root = Path(root_dir)
    if not root.exists():
        return [], {"root": str(root), "missing": True, "observations": 0}

    eff_rules = list(synced_rules) if synced_rules is not None else load_synced_location_rules(None)
    observations: list[dict[str, Any]] = []
    export_files: list[Path] = []
    jsonl_files: list[Path] = []
    files_skipped = 0
    files_unchanged = 0
    errors: list[str] = []
    sr_label = source_root_label or root.name

    def _is_unchanged(fp: Path, st_size: int) -> bool:
        if not known_file_sizes:
            return False
        ckey = _canonical_copy_uri(fp, synced_rules=eff_rules).casefold()
        prev = known_file_sizes.get(ckey)
        return prev is not None and prev == st_size

    stack: list[Path] = [root] if root.is_dir() else []
    if root.is_file():
        try:
            sz = int(root.stat().st_size)
        except OSError:
            sz = 0
        if sz > 0 and _is_unchanged(root, sz):
            files_unchanged += 1
        elif include_exports and EXPORT_JSON_RE.match(root.name):
            export_files.append(root)
        elif include_jsonl and is_session_jsonl_name(root.name) and not is_non_session_jsonl(root.parts, root.name):
            jsonl_files.append(root)

    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        subdirs: list[Path] = []
        for entry in entries:
            low = entry.name.casefold()
            try:
                if entry.is_dir(follow_symlinks=False):
                    if low not in exclude_dirs:
                        subdirs.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    is_exp = include_exports and bool(EXPORT_JSON_RE.match(entry.name))
                    is_jl = include_jsonl and is_session_jsonl_name(entry.name)
                    if not is_exp and not is_jl:
                        continue
                    fp = Path(entry.path)
                    if is_jl and is_non_session_jsonl(fp.parts, entry.name):
                        files_skipped += 1
                        continue
                    st_size = int(entry.stat(follow_symlinks=False).st_size)
                    if st_size <= 0:
                        files_skipped += 1
                        continue
                    if _is_unchanged(fp, st_size):
                        files_unchanged += 1
                        continue
                    if is_exp:
                        export_files.append(fp)
                    else:
                        jsonl_files.append(fp)
            except OSError:
                continue
        stack.extend(reversed(subdirs))

    for fp in export_files:
        try:
            st = fp.stat()
            if st.st_size <= 0:
                files_skipped += 1
                continue
            observations.extend(
                collect_export_json_bytes(
                    fp.read_bytes(),
                    copy_key=_canonical_copy_uri(fp, synced_rules=eff_rules),
                    source_label="auto",
                    file_size=int(st.st_size),
                    archive_mtime=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                    source_root=sr_label,
                )
            )
        except Exception as exc:
            if len(errors) < 25:
                errors.append(f"{fp}: {exc}")

    if jsonl_files:
        tasks = [(str(fp), source_label, sr_label, eff_rules) for fp in jsonl_files]
        workers = max_workers if max_workers is not None else min(8, os.cpu_count() or 4)
        if workers > 1 and len(tasks) >= 32:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for res in pool.map(_fast_scan_jsonl_copy, tasks):
                    if res is not None:
                        observations.append(res)
                    else:
                        files_skipped += 1
        else:
            for t in tasks:
                res = _fast_scan_jsonl_copy(t)
                if res is not None:
                    observations.append(res)
                else:
                    files_skipped += 1

    return observations, {
        "root": str(root),
        "files_scanned": len(export_files) + len(jsonl_files),
        "files_unchanged": files_unchanged,
        "files_skipped": files_skipped,
        "observations": len(observations),
        "errors": errors,
    }


def collect_hermes_sqlite_copies(
    db_path: str | Path,
    *,
    host: str = "alex-mac",
    uri_prefix: str = "sqlite://alex-mac/.hermes/state.db",
) -> list[dict[str, Any]]:
    """Read-only collector for Hermes `~/.hermes/state.db` (`sessions` table)."""
    p = Path(db_path)
    if not p.is_file():
        return []
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5.0)
    try:
        rows = con.execute(
            """
            SELECT id, source, model, parent_session_id, started_at, ended_at,
                   last_activity_at, message_count, title, display_name, cwd
            FROM sessions
            """
        ).fetchall()
    finally:
        con.close()

    out: list[dict[str, Any]] = []
    for sid, src, model, pid, s_at, e_at, act_at, m_cnt, title, dname, cwd in rows:
        if not sid:
            continue
        uid = str(sid).strip()
        began = valid_session_time(s_at)
        ended = valid_session_time(e_at or act_at or s_at)
        copy_key = f"{uri_prefix}#{uid}"
        eff_title = _no_nul(first_line(str(title or dname or ""))) or None
        out.append({
            "uid": uid,
            "harness": "hermes",
            "parent_uid": str(pid).strip() if pid else None,
            "subagent": bool(pid),
            "copy_key": copy_key,
            "address": copy_key,
            "source": "hermes_state_db",
            "source_root": f"{host}/.hermes/state.db",
            "host": host,
            "lines": int(m_cnt or 0),
            "messages": int(m_cnt or 0),
            "turns": int(m_cnt or 0),
            "began_at": began,
            "ended_at": ended,
            "title": eff_title,
            "topic": eff_title,
            "cwd": str(cwd).strip() if cwd else None,
            "models": [str(model).strip()] if model and str(model).strip() else [],
            "relation": "live_db",
        })
    return out


def collect_openclaw_sqlite_copies(
    db_path: str | Path,
    *,
    agent_name: str,
    host: str = "alex-mac",
) -> list[dict[str, Any]]:
    """Read-only collector for OpenClaw `~/.openclaw/agents/<agent>/agent/openclaw-agent.sqlite`."""
    p = Path(db_path)
    if not p.is_file():
        return []
    uri_prefix = f"sqlite://{host}/.openclaw/agents/{agent_name}/openclaw-agent.sqlite"
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5.0)
    out: list[dict[str, Any]] = []
    seen_uids: set[str] = set()
    try:
        try:
            node_rows = con.execute(
                """
                SELECT current_session_id, session_key, parent_session_key,
                       created_at, updated_at, last_activity_at, label, display_name
                FROM session_nodes
                """
            ).fetchall()
        except sqlite3.OperationalError:
            node_rows = []
        for sid, skey, pkey, c_at, u_at, a_at, label, dname in node_rows:
            uid = str(sid or "").strip()
            if not uid:
                continue
            seen_uids.add(uid.lower())
            # OpenClaw stores timestamps in epoch milliseconds
            def _ms(v: Any) -> datetime | None:
                if v is None:
                    return None
                fv = float(v)
                return valid_session_time(fv / 1000.0 if fv > 1e11 else fv)

            began = _ms(c_at or u_at)
            ended = _ms(a_at or u_at or c_at)
            copy_key = f"{uri_prefix}#{uid}"
            eff_title = _no_nul(first_line(str(display_name := (dname or label or skey or "")))) or None
            out.append({
                "uid": uid,
                "harness": "openclaw",
                "parent_uid": None,
                "subagent": bool(pkey),
                "copy_key": copy_key,
                "address": copy_key,
                "source": "openclaw_sqlite",
                "source_root": f"{host}/.openclaw/{agent_name}",
                "host": host,
                "began_at": began,
                "ended_at": ended,
                "title": eff_title,
                "topic": eff_title,
                "models": [],
                "relation": "live_db",
            })

        try:
            arc_rows = con.execute(
                "SELECT session_id, archive_path, archived_at FROM session_transcript_archives"
            ).fetchall()
        except sqlite3.OperationalError:
            arc_rows = []
        for sid, apath, a_at in arc_rows:
            uid = str(sid or "").strip()
            if not uid:
                continue
            fv = float(a_at) if a_at is not None else None
            ts = valid_session_time(fv / 1000.0 if (fv and fv > 1e11) else fv)
            addr = f"file://{host}/{str(apath).lstrip('/')}" if apath else f"{uri_prefix}#archive/{uid}"
            out.append({
                "uid": uid,
                "harness": "openclaw",
                "parent_uid": None,
                "subagent": False,
                "copy_key": addr,
                "address": addr,
                "source": "openclaw_archive",
                "source_root": f"{host}/.openclaw/{agent_name}",
                "host": host,
                "began_at": ts,
                "ended_at": ts,
                "compressed": "zst" if str(apath or "").lower().endswith(".zst") else None,
                "relation": "archive",
            })
    finally:
        con.close()
    return out


def _settle_waiting_subagent_parents(cur: Any) -> None:
    """Link subagent rows whose `meta.parent_uid` now matches a registered parent session."""
    cur.execute(
        f"""
        UPDATE sessions.sessions child
        SET parent_id = parent.id, updated = now()
        FROM ONLY sessions.sessions parent
        WHERE child.parent_id IS NULL
          AND child.meta->>'parent_uid' IS NOT NULL
          AND lower(parent.meta->>'uid') = lower(child.meta->>'parent_uid')
          AND child.id <> parent.id
          AND (child.flags & {int(READ_ONLY)}) = 0
          AND child.status <> 'rejected'
          AND (child.flags & {int(Flags.DELETED)}) = 0
        """
    )


def _fetch_existing_sessions_for_batch(
    cur: Any,
    batch_uids: Sequence[str],
) -> tuple[
    dict[tuple[str | None, str], tuple[Any, ...]],
    dict[str, tuple[Any, ...]],
    dict[str, tuple[Any, ...]],
]:
    """Load ONLY the existing `sessions.sessions` rows matching `batch_uids` (bounded O(batch_size) RAM)."""
    exact_candidates: set[str] = set()
    lower_candidates: set[str] = set()
    for u in batch_uids:
        if not u:
            continue
        exact_candidates.add(u)
        lo = u.lower()
        exact_candidates.add(lo)
        exact_candidates.add(u.upper())
        lower_candidates.add(lo)

    by_h_uid: dict[tuple[str | None, str], tuple[Any, ...]] = {}
    by_uid_any: dict[str, tuple[Any, ...]] = {}
    by_alias: dict[str, tuple[Any, ...]] = {}
    if not exact_candidates:
        return by_h_uid, by_uid_any, by_alias

    seen_sids: set[str] = set()

    def _ingest_rows(rows: Sequence[tuple[Any, ...]]) -> None:
        for rec in rows:
            sid, h, u, fl, dt, mt, st, lo, hi, pid = rec
            sid_s = str(sid)
            if sid_s in seen_sids:
                continue
            seen_sids.add(sid_s)
            hn = normalize_harness(h)
            un = str(u).lower()
            info = (sid_s, hn, str(u), int(fl or 0), dict(dt or {}), dict(mt or {}), st, lo, hi, pid)
            by_h_uid[(hn, un)] = info
            if un not in by_uid_any or hn is not None:
                by_uid_any[un] = info
            for a in (mt or {}).get("aliases") or ():
                by_alias[str(a).lower()] = info

    # 1. Primary index lookup via `idx_sessions_sessions_uid`
    cur.execute(
        """
        SELECT id::text, meta->>'harness', meta->>'uid', flags, data, meta, status,
               lower(span), upper(span), parent_id::text
        FROM ONLY sessions.sessions
        WHERE meta->>'uid' = ANY(%s)
        """,
        (sorted(exact_candidates),),
    )
    _ingest_rows(cur.fetchall())

    # 2. Alias lookup via `idx_sessions_sessions_aliases_gin` for any UIDs not matched directly
    unmatched_uids = sorted(u for u in lower_candidates if u not in by_uid_any)
    if unmatched_uids:
        cur.execute(
            """
            SELECT id::text, meta->>'harness', meta->>'uid', flags, data, meta, status,
                   lower(span), upper(span), parent_id::text
            FROM ONLY sessions.sessions
            WHERE meta->>'uid' IS NOT NULL
              AND meta->'aliases' ?| %s
            """,
            (unmatched_uids,),
        )
        _ingest_rows(cur.fetchall())

    return by_h_uid, by_uid_any, by_alias


def register_session_copies_to_d26(
    observations: Iterable[Mapping[str, Any]],
    d26_pg_url: str,
    *,
    managed_by: str = "dagster26_register",
    dry_run: bool = False,
    batch_size: int = 500,
    settle_parents: bool = True,
    log=print,
) -> dict[str, Any]:
    """Metadata-only bounded-memory batch upserter into `d26.sessions.sessions` (0x2001) and `d26.sessions.links` (`source_file`).

    Guarantees:
    - NEVER inserts, updates, or deletes rows in `sessions.messages` (0x2002).
    - NEVER modifies `Flags.RO` rows or resurrects `status='rejected'` / `Flags.DELETED` tombstones.
    - NEVER overwrites `canonical_source` or downgrades `copy_status` on already-imported sessions (`ready`/`conflict`/`live_stream`).
    - Records every discovered copy in `meta.files[copy_key]` with size/lines/messages/turns/span/archive_mtime so Alex
      can compare all copies before choosing which copy to import.
    - Processes sessions in bounded batches (`batch_size`) using indexed per-batch lookups so peak RSS stays bounded
      even on 50k+ session tables (never `fetchall()`s all of `sessions.sessions` or `sessions.links`).
    """
    import psycopg2
    from psycopg2.extras import execute_values

    # Group incoming observations by normalized (harness, uid) without duplicating full list
    grouped: dict[tuple[str | None, str], list[dict[str, Any]]] = defaultdict(list)
    uid_harnesses: dict[str, set[str]] = defaultdict(set)
    observations_in = 0

    for obs in observations:
        raw_uid = obs.get("uid")
        norm_uid, comp_parent, comp_sub, alias = normalize_session_uid(str(raw_uid) if raw_uid is not None else None)
        if not norm_uid:
            continue
        h = normalize_harness(obs.get("harness"))
        norm_parent, _, _, _ = normalize_session_uid(obs.get("parent_uid") or comp_parent)
        if norm_parent == norm_uid:
            norm_parent = None
        item = dict(obs)
        item["uid"] = norm_uid
        item["harness"] = h
        item["parent_uid"] = norm_parent
        item["subagent"] = bool(obs.get("subagent") or comp_sub or norm_parent)
        if alias:
            item["aliases"] = sorted({*(obs.get("aliases") or ()), alias})
        observations_in += 1
        if h:
            uid_harnesses[norm_uid].add(h)
        grouped[(h, norm_uid)].append(item)

    # Fold harness=None buckets into the single known harness for that UID when unambiguous
    none_keys = [k for k in grouped if k[0] is None]
    for _, uid in none_keys:
        hs = uid_harnesses.get(uid)
        if hs and len(hs) == 1:
            sole_h = next(iter(hs))
            items_none = grouped.pop((None, uid))
            for it in items_none:
                it["harness"] = sole_h
            grouped[(sole_h, uid)].extend(items_none)
    uid_harnesses.clear()

    if not grouped:
        return {
            "observations_in": 0,
            "unique_sessions_seen": 0,
            "sessions_inserted": 0,
            "sessions_updated": 0,
            "copies_added": 0,
            "links_inserted": 0,
            "skipped_rejected": 0,
            "skipped_ro": 0,
            "dry_run": dry_run,
        }

    eff_batch = max(1, int(batch_size))
    now_iso = datetime.now(UTC).isoformat()
    con = psycopg2.connect(d26_pg_url)
    sessions_inserted = 0
    sessions_updated = 0
    copies_added = 0
    links_inserted = 0
    skipped_rejected = 0
    skipped_ro = 0
    by_harness: dict[str, int] = defaultdict(int)
    unique_sessions_seen = len(grouped)
    sorted_keys = sorted(grouped.keys(), key=lambda k: (k[1], k[0] or ""))

    try:
        with con.cursor() as cur:
            for start_idx in range(0, len(sorted_keys), eff_batch):
                batch_keys = sorted_keys[start_idx : start_idx + eff_batch]
                batch_items: list[tuple[str | None, str, list[dict[str, Any]]]] = [
                    (h, uid, grouped.pop((h, uid))) for h, uid in batch_keys
                ]

                # 1. Load ONLY existing sessions matching this batch's UIDs & parent_uids
                batch_lookup_uids: set[str] = set()
                candidate_uris: set[str] = set()
                for _, uid, obs_list in batch_items:
                    batch_lookup_uids.add(uid)
                    for o in obs_list:
                        p_u = o.get("parent_uid")
                        if isinstance(p_u, str) and p_u:
                            batch_lookup_uids.add(p_u)
                        if not o.get("fs_file_id"):
                            for u in (o.get("archive_uri"), o.get("copy_key"), o.get("address")):
                                if isinstance(u, str) and u and "!" not in u and "#" not in u:
                                    candidate_uris.add(u.rstrip("/").lower())

                by_h_uid, by_uid_any, by_alias = _fetch_existing_sessions_for_batch(
                    cur, sorted(batch_lookup_uids)
                )

                # 2. Load fs.files URI -> id lookup scoped strictly to this batch's unresolved URIs
                #    (`meta->>'uri' IS NOT NULL` matches partial index `idx_fs_files_uri_lower_rtrim`).
                fs_id_by_uri: dict[str, str] = {}
                if candidate_uris:
                    cur.execute(
                        """
                        SELECT lower(rtrim(meta->>'uri', '/')), id::text
                        FROM ONLY fs.files
                        WHERE meta->>'uri' IS NOT NULL
                          AND lower(rtrim(meta->>'uri', '/')) = ANY(%s)
                          AND (coalesce(flags, 0) & %s) = 0
                        """,
                        (sorted(candidate_uris), int(Flags.DELETED)),
                    )
                    for u_low, fid in cur.fetchall():
                        if u_low and fid:
                            fs_id_by_uri[str(u_low)] = str(fid)

                # 3. Resolve/mint persistent 0x2001 IDs for this batch
                id_by_h_uid: dict[tuple[str | None, str], str] = {k: v[0] for k, v in by_h_uid.items()}
                id_by_uid: dict[str, str] = {k: v[0] for k, v in by_uid_any.items()}
                resolved: list[tuple[str, str | None, str, tuple[Any, ...] | None, list[dict[str, Any]]]] = []
                batch_existing_sids: list[str] = []

                for h, uid, obs_list in batch_items:
                    hit = (
                        by_h_uid.get((h, uid))
                        or by_h_uid.get((None, uid))
                        or by_uid_any.get(uid)
                        or by_alias.get(uid)
                    )
                    if hit:
                        sid = hit[0]
                        canon_uid = hit[2]
                        batch_existing_sids.append(sid)
                    else:
                        sid = str(ShardUUID.create(Shard.SESSIONS_SESSIONS))
                        canon_uid = uid
                    id_by_h_uid[(h, canon_uid.lower())] = sid
                    id_by_uid.setdefault(canon_uid.lower(), sid)
                    id_by_uid.setdefault(uid, sid)
                    resolved.append((sid, h, canon_uid, hit, obs_list))

                # 4. Load ONLY existing source_file links for this batch's existing sessions
                existing_links: set[tuple[str, str]] = set()
                if batch_existing_sids:
                    cur.execute(
                        """
                        SELECT from_id::text, to_id::text
                        FROM ONLY sessions.links
                        WHERE type = 'source_file'
                          AND from_id = ANY(%s::uuid[])
                        """,
                        (batch_existing_sids,),
                    )
                    existing_links = {(str(r[0]), str(r[1])) for r in cur.fetchall() if r[0] and r[1]}

                upsert_rows: list[tuple[Any, ...]] = []
                link_rows: list[tuple[Any, ...]] = []
                seen_new_links: set[tuple[str, str]] = set()

                for sid, h, canon_uid, hit, obs_list in resolved:
                    if hit:
                        _, old_h, _, old_flags, old_data, old_meta, old_status, old_lo, old_hi, old_pid = hit
                        if _is_rejected(old_status, old_flags):
                            skipped_rejected += 1
                            continue
                        if old_flags & int(READ_ONLY):
                            skipped_ro += 1
                            continue
                        existing_arg = {
                            "kind": old_h,
                            "data": old_data,
                            "meta": old_meta,
                            "span_start": old_lo,
                            "span_end": old_hi,
                        }
                        is_new = False
                    else:
                        old_h, old_flags, old_data, old_meta, old_status, old_lo, old_hi, old_pid = (
                            None, 0, {}, {}, None, None, None, None
                        )
                        existing_arg = None
                        is_new = True

                    # Build normalized observations for `reconstruct_session` (strictly relation='metadata' so copy_status never upgrades to 'ready')
                    rec_obs: list[dict[str, Any]] = []
                    for o in obs_list:
                        rec_obs.append({
                            "source": o.get("source") or "register",
                            "address": o.get("address") or o.get("copy_key"),
                            "harness": o.get("harness") or h,
                            "parent_uid": o.get("parent_uid"),
                            "subagent": o.get("subagent"),
                            "sidechain_only": o.get("sidechain_only"),
                            "host": o.get("host"),
                            "cwd": o.get("cwd"),
                            "title": o.get("title"),
                            "topic": o.get("topic"),
                            "models": list(o.get("models") or ()),
                            "turns": o.get("turns"),
                            "messages": o.get("messages"),
                            "began_at": _to_iso_utc(o.get("began_at")) if isinstance(o.get("began_at"), datetime) else o.get("began_at"),
                            "ended_at": _to_iso_utc(o.get("ended_at")) if isinstance(o.get("ended_at"), datetime) else o.get("ended_at"),
                            "source_root": o.get("source_root"),
                            "relation": "metadata",
                            "aliases": list(o.get("aliases") or ()),
                            "stores": [str(o.get("source") or "register")],
                        })

                    rec = reconstruct_session(canon_uid, existing_arg, rec_obs)
                    eff_harness = rec["harness"] or old_h or h

                    # Preserve existing canonical_source / copy_status / state on already-imported sessions
                    data_obj = dict(rec["data"])
                    if old_data.get("canonical_source"):
                        data_obj["canonical_source"] = old_data["canonical_source"]
                    if old_data.get("copy_status") in ("ready", "conflict", "live_stream"):
                        data_obj["copy_status"] = old_data["copy_status"]
                    else:
                        data_obj["copy_status"] = "metadata_only"
                    if "state" not in data_obj:
                        data_obj["state"] = "completed"

                    files_map = dict(old_meta.get("files") or {})
                    changed_files = False
                    for o in obs_list:
                        ckey = str(o.get("copy_key") or o.get("address") or "").strip()
                        if not ckey:
                            continue
                        arc_uri = o.get("archive_uri")
                        fs_lookup_uri = (str(arc_uri) if arc_uri else ckey).rstrip("/").lower()
                        fs_fid = o.get("fs_file_id") or fs_id_by_uri.get(fs_lookup_uri)
                        entry = {
                            "source": o.get("source") or "register",
                            "address": o.get("address") or ckey,
                            "source_root": o.get("source_root"),
                            "archive_uri": arc_uri,
                            "member_path": o.get("member_path"),
                            "archive_mtime": o.get("archive_mtime"),
                            "fs_file_id": fs_fid,
                            "file_size": o.get("file_size"),
                            "lines": o.get("lines"),
                            "turns": o.get("turns"),
                            "messages": o.get("messages"),
                            "began_at": _to_iso_utc(o.get("began_at")) if isinstance(o.get("began_at"), datetime) else o.get("began_at"),
                            "ended_at": _to_iso_utc(o.get("ended_at")) if isinstance(o.get("ended_at"), datetime) else o.get("ended_at"),
                            "title": o.get("title"),
                            "compressed": o.get("compressed"),
                            "relation": o.get("relation") or "copy",
                            "read_at": now_iso,
                        }
                        clean_entry = {k: v for k, v in entry.items() if v is not None}
                        prev_entry = files_map.get(ckey)
                        if prev_entry is None:
                            copies_added += 1
                            changed_files = True
                            files_map[ckey] = clean_entry
                        else:
                            # Preserve richer parsed copy metrics/source when a metadata-only pass sees the same copy again.
                            incoming_meta_only = str(clean_entry.get("source") or "") in _METADATA_ONLY_SOURCES
                            prev_has_parsed = (
                                prev_entry.get("lines") is not None
                                or prev_entry.get("turns") is not None
                                or str(prev_entry.get("source") or "") not in _METADATA_ONLY_SOURCES
                            )
                            if incoming_meta_only and prev_has_parsed:
                                merged_e = dict(prev_entry)
                                for mk, mv in clean_entry.items():
                                    if mk not in ("source", "relation", "read_at") and merged_e.get(mk) is None:
                                        merged_e[mk] = mv
                            else:
                                if prev_entry.get("relation") in ("canonical", "conflict", "identical", "prefix"):
                                    clean_entry["relation"] = prev_entry["relation"]
                                merged_e = {**prev_entry, **clean_entry}
                            merged_e.pop("gone_at", None)
                            prev_cmp = {k: v for k, v in prev_entry.items() if k != "read_at"}
                            merged_cmp = {k: v for k, v in merged_e.items() if k != "read_at"}
                            if merged_cmp != prev_cmp:
                                changed_files = True
                                files_map[ckey] = merged_e

                        if fs_fid and (sid, fs_fid) not in existing_links and (sid, fs_fid) not in seen_new_links:
                            seen_new_links.add((sid, fs_fid))
                            links_inserted += 1
                            link_rows.append((
                                str(ShardUUID.create(Shard.SESSIONS_LINKS)),
                                "source_file",
                                eff_harness or "session",
                                "active",
                                0,
                                sid,
                                fs_fid,
                                _json_dumps({
                                    "uri": str(arc_uri or ckey),
                                    "member_path": o.get("member_path"),
                                    "source": o.get("source") or "register",
                                }),
                                _json_dumps({"display_name": f"{canon_uid} -> {arc_uri or ckey}", "managed_by": managed_by}),
                            ))

                    meta_obj = dict(rec["meta"])
                    if is_retired_session_title(old_meta.get("display_name")) and not is_retired_session_title(meta_obj.get("display_name")):
                        meta_obj["display_name"] = old_meta["display_name"]
                    if is_retired_session_title(old_data.get("title")) and not is_retired_session_title(data_obj.get("title")):
                        data_obj["title"] = old_data["title"]
                    meta_obj["files"] = files_map
                    meta_obj["copies"] = len(files_map)
                    meta_obj["managed_by"] = old_meta.get("managed_by") or managed_by
                    meta_obj.pop("gone_at", None)

                    p_uid = rec["parent_uid"]
                    parent_id = old_pid or (
                        (id_by_h_uid.get((eff_harness, p_uid.lower())) or id_by_uid.get(p_uid.lower()))
                        if p_uid
                        else None
                    )
                    if parent_id == sid:
                        parent_id = None
                    span_str = _to_span_str(rec["span_start"], rec["span_end"])
                    eff_status = old_status if old_status in Status else str(Status.ACTIVE)
                    eff_status, eff_flags = enforce_retired_session_fields(
                        eff_status,
                        old_flags,
                        data_obj,
                        meta_obj,
                        extra_titles=(old_meta.get("display_name"), old_data.get("title")),
                        old_status=old_status,
                        old_flags=old_flags,
                    )

                    if not is_new:
                        old_span_str = _to_span_str(old_lo, old_hi)
                        eff_kind_after = old_h or eff_harness
                        eff_span_after = old_span_str or span_str
                        eff_pid_after = old_pid or parent_id
                        # Preserve old reconstructed_at if semantic payload is unchanged (files_map/managed_by didn't change).
                        old_meta_cmp = {k: v for k, v in strip_nul(old_meta).items() if k != "reconstructed_at"}
                        new_meta_cmp = {k: v for k, v in strip_nul(meta_obj).items() if k != "reconstructed_at"}
                        if (
                            not changed_files
                            and eff_kind_after == old_h
                            and eff_status == old_status
                            and eff_flags == old_flags
                            and eff_pid_after == old_pid
                            and eff_span_after == old_span_str
                            and strip_nul(data_obj) == strip_nul(old_data)
                            and new_meta_cmp == old_meta_cmp
                        ):
                            continue

                    if is_new:
                        sessions_inserted += 1
                    else:
                        sessions_updated += 1
                    by_harness[eff_harness or "unknown"] += 1

                    upsert_rows.append((
                        sid,
                        "session",
                        eff_harness,
                        eff_status,
                        eff_flags,
                        parent_id,
                        span_str,
                        _json_dumps(data_obj),
                        _json_dumps(meta_obj),
                    ))

                if not dry_run:
                    if upsert_rows:
                        execute_values(
                            cur,
                            f"""
                            INSERT INTO sessions.sessions (
                                id, type, kind, status, flags, parent_id, span, data, meta, updated
                            )
                            VALUES %s
                            ON CONFLICT (id) DO UPDATE SET
                                kind = coalesce(sessions.sessions.kind, EXCLUDED.kind),
                                status = CASE WHEN {RETIRED_OR_ARCHIVED_CONFLICT_SQL} THEN 'archived' ELSE sessions.sessions.status END,
                                flags = {CONFLICT_FLAGS_SQL},
                                parent_id = coalesce(sessions.sessions.parent_id, EXCLUDED.parent_id),
                                span = coalesce(sessions.sessions.span, EXCLUDED.span),
                                data = (EXCLUDED.data || {CONFLICT_DATA_ARCHIVE_SUFFIX_SQL}),
                                meta = {CONFLICT_META_SQL},
                                updated = now()
                            WHERE (sessions.sessions.flags & {int(READ_ONLY)}) = 0
                              AND sessions.sessions.status <> 'rejected'
                              AND (sessions.sessions.flags & {int(Flags.DELETED)}) = 0
                              AND (
                                  sessions.sessions.kind,
                                  sessions.sessions.status,
                                  sessions.sessions.flags,
                                  sessions.sessions.parent_id,
                                  sessions.sessions.span,
                                  sessions.sessions.data,
                                  sessions.sessions.meta
                              ) IS DISTINCT FROM (
                                  coalesce(sessions.sessions.kind, EXCLUDED.kind),
                                  CASE WHEN {RETIRED_OR_ARCHIVED_CONFLICT_SQL} THEN 'archived' ELSE sessions.sessions.status END,
                                  {CONFLICT_FLAGS_SQL},
                                  coalesce(sessions.sessions.parent_id, EXCLUDED.parent_id),
                                  coalesce(sessions.sessions.span, EXCLUDED.span),
                                  (EXCLUDED.data || {CONFLICT_DATA_ARCHIVE_SUFFIX_SQL}),
                                  {CONFLICT_META_SQL}
                              )
                            """,
                            upsert_rows,
                            template="(%s::uuid, %s, %s, %s, %s, %s::uuid, %s::tstzrange, %s::jsonb, %s::jsonb, now())",
                            page_size=250,
                        )
                        # Clamp sessions.sessions.span strictly to actual MIN(m.ts)..MAX(m.ts) of stored messages
                        # so metadata-only fs.files mtime never stretches upper(span).
                        cur.execute(
                            f"""
                            WITH msg_bounds AS (
                                SELECT
                                    parent_id,
                                    min(ts) AS m_lo,
                                    max(ts) AS m_hi
                                FROM ONLY sessions.messages
                                WHERE parent_id = ANY(%s::uuid[])
                                  AND ts IS NOT NULL
                                GROUP BY parent_id
                            )
                            UPDATE sessions.sessions s
                            SET span = tstzrange(mb.m_lo, greatest(mb.m_hi, mb.m_lo + interval '1 second'), '[]'),
                                updated = now()
                            FROM msg_bounds mb
                            WHERE s.id = mb.parent_id
                              AND (s.flags & {int(READ_ONLY)}) = 0
                              AND s.span IS DISTINCT FROM tstzrange(mb.m_lo, greatest(mb.m_hi, mb.m_lo + interval '1 second'), '[]')
                            """,
                            ([r[0] for r in upsert_rows],),
                        )

                    if link_rows:
                        execute_values(
                            cur,
                            """
                            INSERT INTO sessions.links (id, type, kind, status, flags, from_id, to_id, data, meta)
                            VALUES %s
                            ON CONFLICT (id) DO NOTHING
                            """,
                            link_rows,
                            template="(%s::uuid, %s, %s, %s, %s, %s::uuid, %s::uuid, %s::jsonb, %s::jsonb)",
                            page_size=250,
                        )
                    if upsert_rows or link_rows:
                        con.commit()

                # Explicitly release per-batch working sets before next chunk
                del by_h_uid, by_uid_any, by_alias, fs_id_by_uri, existing_links
                del id_by_h_uid, id_by_uid, resolved, upsert_rows, link_rows, batch_items

            if not dry_run and settle_parents and (sessions_inserted or sessions_updated):
                _settle_waiting_subagent_parents(cur)
                con.commit()
    finally:
        con.close()

    summary = {
        "observations_in": observations_in,
        "unique_sessions_seen": unique_sessions_seen,
        "sessions_inserted": sessions_inserted,
        "sessions_updated": sessions_updated,
        "copies_added": copies_added,
        "links_inserted": links_inserted,
        "skipped_rejected": skipped_rejected,
        "skipped_ro": skipped_ro,
        "by_harness": dict(sorted(by_harness.items())),
        "dry_run": dry_run,
    }
    log(
        f"register_session_copies_to_d26 ({'DRY-RUN' if dry_run else 'APPLIED'}): "
        f"obs={observations_in} unique={unique_sessions_seen} inserted={sessions_inserted} "
        f"updated={sessions_updated} copies_added={copies_added} links={links_inserted} "
        f"by_harness={summary['by_harness']}"
    )
    return summary


def register_d26_fs_archives_uids(
    d26_pg_url: str,
    *,
    extra_archives: Sequence[str | Path] = (),
    locations: Mapping[str, Any] | None = None,
    synced_rules: Sequence[tuple[str, str]] | None = None,
    allow_smb_mounts: bool = False,
    skip_known_archives: bool = True,
    dry_run: bool = False,
    log=print,
) -> dict[str, Any]:
    """Discover locally-hydrated LLM archives in `d26.fs.files` (+ `extra_archives`), recognize & register UIDs metadata-only.

    Strictly local-first by default (`allow_smb_mounts=False`): resolves canonical server URIs (`smb://...`, `m365://...`)
    to hydrated local synced copies on THIS host via `synced_rules` (`d26.fs.links` `synced_to` + `dagster.yaml`) and
    ties every registered UID & copy descriptor back to its canonical server URI without walking SMB on servers.
    """
    import psycopg2
    from ..fs.archive_recognition import recognize_archive_listing

    eff_rules = list(synced_rules) if synced_rules is not None else load_synced_location_rules(d26_pg_url)
    this_host = socket.gethostname().split(".")[0].casefold()

    target_archives: dict[str, tuple[Path, str, str | None, int | None]] = {}

    with psycopg2.connect(d26_pg_url) as con:
        with con.cursor() as cur:
            cur.execute(
                """
                SELECT id::text, meta->>'uri', data->>'archive_indexed', data->'recognized_datasets',
                       (data->>'session_uids_scanned_size')::bigint
                FROM ONLY fs.files
                WHERE (coalesce(flags, 0) & %s) = 0
                  AND status <> 'rejected'
                  AND (type = 'archive' OR coalesce((data->>'is_archive')::boolean, false))
                  AND meta->>'uri' IS NOT NULL
                """,
                (int(Flags.DELETED),),
            )
            fs_archives = cur.fetchall()

            recognized_updates: list[tuple[str, str]] = []
            for fid, uri, arc_idx, rd, scanned_sz in fs_archives:
                if not uri:
                    continue
                if any(pat.search(uri) for pat in ARCHIVE_NOISE_PATTERNS):
                    continue
                local_p = resolve_local_copy_for_uri(
                    str(uri),
                    eff_rules,
                    this_host=this_host,
                    locations=locations,
                    allow_smb_mounts=allow_smb_mounts,
                )
                if local_p is None:
                    continue

                is_llm = False
                if isinstance(rd, list) and any(
                    k in ("chatgpt_export", "claude_export", "llm_sessions", "google_takeout")
                    for k in rd
                ):
                    is_llm = True
                else:
                    # Run lightweight header-only recognition on candidate/watched archives not yet recognized
                    uri_low = str(uri).lower()
                    should_probe = (
                        is_probable_llm_archive_uri(str(uri))
                        or "/downloads/" in uri_low
                        or "/archive/lake/sessions/" in uri_low
                        or "takeout" in uri_low
                    )
                    if rd is None and should_probe and detect_archive_format(local_p.name) in ("zip", "rar", "tar", "tar_gz", "tar_bz2", "tar_xz"):
                        listing = list_archive(local_p, max_nested_depth=0, max_members=DEFAULT_MAX_MEMBERS, max_stream_bytes=50 * 1024 * 1024)
                        if listing.indexed:
                            rec = recognize_archive_listing(
                                [m.member_path for m in listing.members if not m.is_dir],
                                archive_name=local_p.name,
                            )
                            rec_kinds = [d.kind for d in rec.datasets]
                            patch = {
                                "archive_indexed": True,
                                "archive_index_source": "dagster26_register",
                                "archive_content": rec.to_dict(),
                                "recognized_datasets": rec_kinds,
                                "recognized_categories": list(rec.categories),
                                "recognized_summary": rec.summary,
                            }
                            recognized_updates.append((json.dumps(patch, ensure_ascii=False), str(fid)))
                            if any(k in ("chatgpt_export", "claude_export", "llm_sessions", "google_takeout") for k in rec_kinds):
                                is_llm = True

                if is_llm:
                    real_k = os.path.normcase(str(local_p.resolve()))
                    if real_k not in target_archives:
                        canon_u = _canonical_copy_uri(str(uri), synced_rules=eff_rules)
                        target_archives[real_k] = (
                            local_p,
                            canon_u,
                            str(fid),
                            int(scanned_sz) if scanned_sz is not None else None,
                        )

            if recognized_updates and not dry_run:
                for patch_json, fid in recognized_updates:
                    cur.execute(
                        f"""
                        UPDATE fs.files
                        SET data = coalesce(data, '{{}}'::jsonb) || %s::jsonb, updated = now()
                        WHERE id = %s::uuid AND (coalesce(flags, 0) & {int(READ_ONLY)}) = 0
                        """,
                        (patch_json, fid),
                    )
                con.commit()

    for extra in extra_archives:
        ep = Path(extra)
        if ep.is_file() and not is_offline_placeholder(ep) and detect_archive_format(ep.name):
            real_k = os.path.normcase(str(ep.resolve()))
            if real_k not in target_archives:
                canon_u = _canonical_copy_uri(ep, synced_rules=eff_rules)
                target_archives[real_k] = (ep, canon_u, None, None)

    known_archives: set[str] = set()
    if skip_known_archives:
        _, known_archives = load_registered_copy_signatures(d26_pg_url)

    archive_reports: list[dict[str, Any]] = []
    scanned_fs_stamps: list[tuple[str, str]] = []
    archives_skipped_known = 0
    now_iso = datetime.now(UTC).isoformat()
    tot_obs_in = 0
    tot_unique = 0
    tot_ins = 0
    tot_upd = 0
    tot_copies = 0
    tot_links = 0
    tot_rej = 0
    tot_ro = 0
    tot_by_harness: dict[str, int] = defaultdict(int)

    for local_p, uri, fid, scanned_sz in sorted(target_archives.values(), key=lambda t: t[1]):
        canon_arc = _canonical_copy_uri(uri or local_p, synced_rules=eff_rules).rstrip("/").casefold()
        try:
            cur_sz = int(local_p.stat().st_size)
        except OSError:
            continue
        if skip_known_archives and (
            canon_arc in known_archives or (scanned_sz is not None and scanned_sz == cur_sz)
        ):
            archives_skipped_known += 1
            continue
        obs, st = collect_archive_uid_copies(local_p, archive_uri=uri, synced_rules=eff_rules, log=log)
        if fid:
            for o in obs:
                o["fs_file_id"] = fid
            scanned_fs_stamps.append(
                (
                    json.dumps(
                        {
                            "session_uids_scanned_size": cur_sz,
                            "session_uids_scanned_at": now_iso,
                            "session_uids_observations": len(obs),
                        },
                        ensure_ascii=False,
                    ),
                    fid,
                )
            )
        if obs:
            rs = register_session_copies_to_d26(
                obs, d26_pg_url, dry_run=dry_run, settle_parents=False, log=log
            )
            tot_obs_in += int(rs.get("observations_in", 0))
            tot_unique += int(rs.get("unique_sessions_seen", 0))
            tot_ins += int(rs.get("sessions_inserted", 0))
            tot_upd += int(rs.get("sessions_updated", 0))
            tot_copies += int(rs.get("copies_added", 0))
            tot_links += int(rs.get("links_inserted", 0))
            tot_rej += int(rs.get("skipped_rejected", 0))
            tot_ro += int(rs.get("skipped_ro", 0))
            for hk, hv in (rs.get("by_harness") or {}).items():
                tot_by_harness[str(hk)] += int(hv)
            obs.clear()
            gc.collect()
        archive_reports.append(st)

    if not dry_run and (tot_ins or tot_upd):
        with psycopg2.connect(d26_pg_url) as con:
            with con.cursor() as cur:
                _settle_waiting_subagent_parents(cur)
            con.commit()

    reg_summary = {
        "observations_in": tot_obs_in,
        "unique_sessions_seen": tot_unique,
        "sessions_inserted": tot_ins,
        "sessions_updated": tot_upd,
        "copies_added": tot_copies,
        "links_inserted": tot_links,
        "skipped_rejected": tot_rej,
        "skipped_ro": tot_ro,
        "by_harness": dict(sorted(tot_by_harness.items())),
        "dry_run": dry_run,
    }
    if scanned_fs_stamps and not dry_run:
        with psycopg2.connect(d26_pg_url) as con:
            with con.cursor() as cur:
                for patch_json, fid in scanned_fs_stamps:
                    cur.execute(
                        f"""
                        UPDATE fs.files
                        SET data = coalesce(data, '{{}}'::jsonb) || %s::jsonb, updated = now()
                        WHERE id = %s::uuid AND (coalesce(flags, 0) & {int(READ_ONLY)}) = 0
                        """,
                        (patch_json, fid),
                    )
            con.commit()
    return {
        "archives_processed": len(archive_reports),
        "archives_skipped_known": archives_skipped_known,
        "archives_recognized_in_fs": len(recognized_updates),
        "archive_reports": archive_reports,
        **reg_summary,
    }


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def register_d26_fs_metadata_uids(
    d26_pg_url: str,
    *,
    dry_run: bool = False,
    fetch_batch_size: int = 1000,
    flush_batch_size: int = 2000,
    log=print,
) -> dict[str, Any]:
    """Pure Postgres streaming metadata-only UID & copy registration from already-indexed `d26.fs.files` (ZERO filesystem / ZERO SMB I/O).

    Consumes three clean metadata sources already populated in `d26.fs.files` via server-side cursors and bounded
    flush batches so peak RSS stays bounded (<250 MiB) even across millions of `fs.files` rows:
      1. Locally-identified `session`/`export` rows carrying `data.sessions` or `data.session_uid`.
      2. Locally- or M365-indexed archive member rows (`data.archive_uri` + `data.member_path`) whose member path
         matches a UUID/agent-named session file (`classify_archive_member`).
      3. Synology Drive (`view-db.sqlite`) / SharePoint delta (`smb://`, `m365://`) `.jsonl`/`.jsonl.zst` rows under
         active harness session directories carrying an unambiguous harness & UUID/agent filename.
    """
    import psycopg2

    eff_fetch = max(100, int(fetch_batch_size))
    eff_flush = max(200, int(flush_batch_size))
    observations: list[dict[str, Any]] = []
    identified_rows_read = 0
    archive_members_read = 0
    synced_path_rows_read = 0

    tot_obs_in = 0
    tot_unique = 0
    tot_ins = 0
    tot_upd = 0
    tot_copies = 0
    tot_links = 0
    tot_rej = 0
    tot_ro = 0
    tot_by_harness: dict[str, int] = defaultdict(int)

    def _flush_observations() -> None:
        nonlocal tot_obs_in, tot_unique, tot_ins, tot_upd, tot_copies, tot_links, tot_rej, tot_ro
        if not observations:
            return
        rs = register_session_copies_to_d26(
            observations,
            d26_pg_url,
            managed_by="dagster26_fs_metadata",
            dry_run=dry_run,
            settle_parents=False,
            log=log,
        )
        tot_obs_in += int(rs.get("observations_in", 0))
        tot_unique += int(rs.get("unique_sessions_seen", 0))
        tot_ins += int(rs.get("sessions_inserted", 0))
        tot_upd += int(rs.get("sessions_updated", 0))
        tot_copies += int(rs.get("copies_added", 0))
        tot_links += int(rs.get("links_inserted", 0))
        tot_rej += int(rs.get("skipped_rejected", 0))
        tot_ro += int(rs.get("skipped_ro", 0))
        for hk, hv in (rs.get("by_harness") or {}).items():
            tot_by_harness[str(hk)] += int(hv)
        observations.clear()
        gc.collect()

    with psycopg2.connect(d26_pg_url) as con:
        # 1. Identified session/export rows carrying parsed session metadata (projected JSON keys only — never full `data`/`meta` blobs)
        with con.cursor(name="reg_fs_meta_identified") as cur:
            cur.itersize = eff_fetch
            cur.execute(
                """
                SELECT id::text, type, kind, meta->>'uri', meta->>'host', meta->>'location_uri',
                       lower(span), upper(span),
                       data->'sessions', data->>'session_uid', data->>'harness', data->>'parent_uid',
                       data->>'subagent', data->>'title', data->>'topic', data->>'cwd',
                       data->'models', data->>'turns', data->>'messages',
                       coalesce(data->>'size', data->>'bytes')
                FROM ONLY fs.files
                WHERE (data ? 'session_uid' OR data ? 'sessions')
                  AND meta->>'uri' IS NOT NULL
                  AND status <> 'rejected'
                  AND (coalesce(flags, 0) & 20) = 0
                """
            )
            for (
                fid, ftype, fkind, uri, host, loc_uri, s_lo, s_hi,
                raw_sessions, single_uid, single_harness, single_parent_uid,
                single_subagent, single_title, single_topic, single_cwd,
                single_models, single_turns, single_messages, raw_size,
            ) in cur:
                identified_rows_read += 1
                uri_clean = str(uri).rstrip("/")
                entries = (
                    [s for s in raw_sessions if isinstance(s, Mapping)]
                    if isinstance(raw_sessions, list) and raw_sessions
                    else []
                )
                if not entries and single_uid:
                    entries = [
                        {
                            "uid": single_uid,
                            "harness": single_harness or fkind,
                            "parent_uid": single_parent_uid,
                            "subagent": str(single_subagent or "").lower() in ("true", "1", "t", "yes"),
                            "title": single_title,
                            "topic": single_topic,
                            "cwd": single_cwd,
                            "models": single_models if isinstance(single_models, list) else [],
                            "turns": _safe_int(single_turns),
                            "messages": _safe_int(single_messages),
                            "span_start": s_lo,
                            "span_end": s_hi,
                        }
                    ]
                fsize = _safe_int(raw_size)
                for entry in entries:
                    raw_uid = entry.get("raw_uid") or entry.get("uid")
                    if not raw_uid:
                        continue
                    raw_h = entry.get("harness") or single_harness or fkind
                    eff_h = "claude_ai" if str(raw_h or "").strip().casefold() == "claude_ai" else normalize_harness(raw_h)
                    observations.append({
                        "uid": str(raw_uid),
                        "harness": eff_h,
                        "parent_uid": entry.get("parent_uid"),
                        "subagent": bool(entry.get("subagent")),
                        "sidechain_only": entry.get("sidechain_only"),
                        "copy_key": uri_clean,
                        "address": uri_clean,
                        "fs_file_id": str(fid),
                        "source": "fs_metadata",
                        "source_root": loc_uri,
                        "host": host,
                        "cwd": entry.get("cwd") or cwd_from_path(uri_clean),
                        "title": entry.get("title"),
                        "topic": entry.get("topic"),
                        "models": list(entry.get("models") or ()),
                        "turns": entry.get("turns"),
                        "messages": entry.get("messages"),
                        "file_size": fsize,
                        "began_at": entry.get("span_start") or s_lo,
                        "ended_at": entry.get("span_end") or s_hi,
                        "compressed": "zst" if uri_clean.casefold().endswith(".zst") else None,
                        "relation": "copy",
                    })
                if len(observations) >= eff_flush:
                    _flush_observations()

        _flush_observations()

        # 2. Already-indexed archive member rows in d26.fs.files (zero archive reads, streamed)
        with con.cursor(name="reg_fs_meta_archive_members") as cur:
            cur.itersize = eff_fetch
            cur.execute(
                """
                SELECT id::text, data->>'archive_uri', data->>'member_path',
                       data->>'size', lower(span), upper(span)
                FROM ONLY fs.files
                WHERE data ? 'archive_uri'
                  AND data ? 'member_path'
                  AND coalesce((data->>'is_folder')::boolean, false) = false
                  AND (data->>'member_path' ILIKE '%.jsonl%' OR data->>'member_path' ILIKE '%session_%.json')
                  AND status <> 'rejected'
                  AND (coalesce(flags, 0) & 20) = 0
                """
            )
            for fid, arc_uri, mpath, sz, s_lo, s_hi in cur:
                archive_members_read += 1
                if not arc_uri or not mpath:
                    continue
                if "/cron/runs/" in f"/{str(mpath).lower()}":
                    continue
                arc_clean = str(arc_uri).rstrip("/")
                mp_clean = str(mpath).replace("\\", "/").lstrip("/")
                classified = classify_archive_member(mp_clean, archive_name=posixpath.basename(arc_clean))
                if classified is None:
                    continue
                mkind, h_hint, u_hint = classified
                if mkind not in ("jsonl", "hermes_json") or not u_hint or not h_hint:
                    continue
                member_key = f"{arc_clean}!{mp_clean}"
                observations.append({
                    "uid": u_hint,
                    "harness": h_hint,
                    "parent_uid": None,
                    "subagent": False,
                    "copy_key": member_key,
                    "address": member_key,
                    "fs_file_id": str(fid),
                    "archive_uri": arc_clean,
                    "member_path": mp_clean,
                    "source": "fs_archive_member",
                    "source_root": f"archive/{posixpath.basename(arc_clean)}",
                    "file_size": _safe_int(sz),
                    "began_at": s_lo,
                    "ended_at": s_hi,
                    "compressed": "zst" if mp_clean.casefold().endswith(".zst") else None,
                    "relation": "archive",
                })
                if len(observations) >= eff_flush:
                    _flush_observations()

        _flush_observations()

        # 3. Metadata-synced canonical server session files (Synology view-db.sqlite / M365 delta, streamed)
        with con.cursor(name="reg_fs_meta_synced_paths") as cur:
            cur.itersize = eff_fetch
            cur.execute(
                """
                SELECT id::text, meta->>'uri', meta->>'host',
                       coalesce(data->>'size', data->>'bytes'),
                       lower(span), upper(span), meta->>'location_uri'
                FROM ONLY fs.files
                WHERE (meta->>'uri' LIKE 'smb://%' OR meta->>'uri' LIKE 'm365://%')
                  AND NOT (data ? 'archive_uri')
                  AND NOT (data ? 'session_uid' OR data ? 'sessions')
                  AND (
                      meta->>'uri' ILIKE '%.jsonl'
                      OR meta->>'uri' ILIKE '%.jsonl.zst'
                      OR meta->>'uri' ILIKE '%.jsonl.%zst'
                  )
                  AND status <> 'rejected'
                  AND (coalesce(flags, 0) & 20) = 0
                """
            )
            for fid, uri, host, sz, s_lo, s_hi, loc_uri in cur:
                synced_path_rows_read += 1
                uri_clean = str(uri).rstrip("/")
                low = uri_clean.casefold()
                if "/cron/runs/" in low or "/[relog]/" in low:
                    continue
                if not any(m in low for m in _ACTIVE_SESSION_PATH_MARKERS):
                    continue
                base = posixpath.basename(uri_clean)
                parts = tuple(p for p in uri_clean.split("/") if p)
                if not is_session_jsonl_name(base) or is_non_session_jsonl(parts, base):
                    continue
                h_hint = _infer_harness_from_member_path(uri_clean)
                u_hint = _extract_uid_hint(uri_clean, "jsonl")
                if not h_hint or not u_hint:
                    continue
                observations.append({
                    "uid": u_hint,
                    "harness": h_hint,
                    "parent_uid": None,
                    "subagent": u_hint.startswith("agent-") or "#agent-" in u_hint,
                    "copy_key": uri_clean,
                    "address": uri_clean,
                    "fs_file_id": str(fid),
                    "source": "fs_metadata",
                    "source_root": loc_uri,
                    "host": host,
                    "cwd": cwd_from_path(uri_clean),
                    "file_size": _safe_int(sz),
                    "began_at": s_lo,
                    "ended_at": s_hi,
                    "compressed": "zst" if base.casefold().endswith(".zst") else None,
                    "relation": "copy",
                })
                if len(observations) >= eff_flush:
                    _flush_observations()

        _flush_observations()

    if not dry_run and (tot_ins or tot_upd):
        with psycopg2.connect(d26_pg_url) as con_settle:
            with con_settle.cursor() as cur_s:
                _settle_waiting_subagent_parents(cur_s)
            con_settle.commit()

    return {
        "fs_identified_rows_read": identified_rows_read,
        "fs_archive_members_read": archive_members_read,
        "fs_synced_path_rows_read": synced_path_rows_read,
        "observations_in": tot_obs_in,
        "unique_sessions_seen": tot_unique,
        "sessions_inserted": tot_ins,
        "sessions_updated": tot_upd,
        "copies_added": tot_copies,
        "links_inserted": tot_links,
        "skipped_rejected": tot_rej,
        "skipped_ro": tot_ro,
        "by_harness": dict(sorted(tot_by_harness.items())),
        "dry_run": dry_run,
    }


def register_local_host_session_uids(
    d26_pg_url: str,
    *,
    extra_roots: Sequence[str | Path] = (),
    extra_archives: Sequence[str | Path] = (),
    include_fs_archives: bool = True,
    include_synced_roots: bool = True,
    include_local_harnesses: bool = True,
    include_fs_metadata: bool = True,
    dry_run: bool = False,
    log=print,
) -> dict[str, Any]:
    """Local-first workstation session UID & copy registration using `synced_locations` (ZERO SMB walks, ZERO message writes).

    Runs on a host with fast local copies (`alex-pc`, `alex-laptop`, `alex-mac`):
      1. Resolves this host's synced `Downloads` and `SD.agents` folders dynamically via `d26.fs.links` (`synced_to`)
         and `RAN/_config/services/dagster.yaml` (never hardcoded paths, never SMB mounts).
      2. Indexes locally hydrated archives (`Downloads` privacy exports + any local `d26.fs` archives) and ties
         every UID & copy descriptor directly to its canonical server URI (`smb://s1.karel.in/...`, `m365://...`).
      3. Scans local synced `SD.agents` + native local harness directories (`~/.claude`, `~/.codex`, `~/.gemini`,
         `~/.hermes/state.db`, `~/.openclaw/.../openclaw-agent.sqlite`) incrementally, skipping unchanged files.
      4. Optionally runs `register_d26_fs_metadata_uids` for pure Postgres metadata linkage.
    """
    this_host = socket.gethostname().split(".")[0].casefold()
    synced_rules = load_synced_location_rules(d26_pg_url)

    local_archives: list[Path] = []
    seen_arc: set[str] = set()
    for ep in extra_archives:
        p = Path(ep)
        if p.is_file() and not is_offline_placeholder(p):
            rk = os.path.normcase(str(p.resolve()))
            if rk not in seen_arc:
                seen_arc.add(rk)
                local_archives.append(p)

    local_roots: list[tuple[Path, str]] = []
    seen_root: set[str] = set()

    def _add_root(path: Path, label: str) -> None:
        if not path.is_dir():
            return
        rk = os.path.normcase(str(path.resolve()))
        if rk not in seen_root:
            seen_root.add(rk)
            local_roots.append((path, label))

    if include_synced_roots:
        for loc_u, rem_u in synced_rules:
            disk = _file_uri_to_local_disk_path(loc_u, this_host)
            if not disk:
                continue
            rem_low = rem_u.rstrip("/").casefold()
            p = Path(disk)
            if not p.is_dir():
                continue
            if rem_low.endswith("/downloads"):
                for entry in sorted(p.iterdir()):
                    if entry.is_file() and not is_offline_placeholder(entry) and is_probable_llm_archive_uri(str(entry)):
                        rk = os.path.normcase(str(entry.resolve()))
                        if rk not in seen_arc:
                            seen_arc.add(rk)
                            local_archives.append(entry)
            elif rem_low.endswith("/sd.agents"):
                _add_root(p, "SD.agents")

    if include_local_harnesses:
        home = Path.home()
        for rel, label in (
            (".claude/projects", f"{this_host}/.claude"),
            (".codex/sessions", f"{this_host}/.codex"),
            (".codex/archived_sessions", f"{this_host}/.codex/archived_sessions"),
            (".gemini/antigravity-cli/brain", f"{this_host}/agy-cli"),
            (".gemini/antigravity/brain", f"{this_host}/agy"),
            (".gemini/tmp", f"{this_host}/.gemini/tmp"),
            (".hermes/sessions", f"{this_host}/.hermes"),
        ):
            _add_root(home / rel, label)
        oc_agents = home / ".openclaw" / "agents"
        if oc_agents.is_dir():
            for agent_dir in sorted(oc_agents.iterdir()):
                if agent_dir.is_dir():
                    _add_root(agent_dir / "sessions", f"{this_host}/.openclaw/{agent_dir.name}")

    for er in extra_roots:
        ep = Path(er)
        if ep.is_dir():
            _add_root(ep, ep.name)

    archive_summary: dict[str, Any] = {"archives_processed": 0, "archives_skipped_known": 0}
    if include_fs_archives or local_archives:
        archive_summary = register_d26_fs_archives_uids(
            d26_pg_url,
            extra_archives=local_archives,
            synced_rules=synced_rules,
            allow_smb_mounts=False,
            dry_run=dry_run,
            log=log,
        )

    known_file_sizes, _ = load_registered_copy_signatures(d26_pg_url)

    root_ins = 0
    root_upd = 0
    root_copies = 0
    root_links = 0
    files_scanned = 0
    files_unchanged = 0
    roots_scanned: list[str] = []

    for rpath, rlabel in local_roots:
        roots_scanned.append(str(rpath))
        obs, st = collect_local_root_copies(
            rpath,
            source_label="local_register",
            source_root_label=rlabel,
            synced_rules=synced_rules,
            known_file_sizes=known_file_sizes,
            log=log,
        )
        files_scanned += int(st.get("files_scanned", 0))
        files_unchanged += int(st.get("files_unchanged", 0))
        if obs:
            rs = register_session_copies_to_d26(
                obs,
                d26_pg_url,
                managed_by=f"local_register_{this_host}",
                dry_run=dry_run,
                log=log,
            )
            root_ins += int(rs["sessions_inserted"])
            root_upd += int(rs["sessions_updated"])
            root_copies += int(rs["copies_added"])
            root_links += int(rs["links_inserted"])

    sqlite_obs: list[dict[str, Any]] = []
    if include_local_harnesses:
        home = Path.home()
        hermes_db = home / ".hermes" / "state.db"
        if hermes_db.is_file():
            sqlite_obs.extend(
                collect_hermes_sqlite_copies(
                    hermes_db,
                    host=this_host,
                    uri_prefix=f"sqlite://{this_host}/.hermes/state.db",
                )
            )
        oc_agents = home / ".openclaw" / "agents"
        if oc_agents.is_dir():
            for agent_dir in sorted(oc_agents.iterdir()):
                dbp = agent_dir / "agent" / "openclaw-agent.sqlite"
                if dbp.is_file():
                    sqlite_obs.extend(
                        collect_openclaw_sqlite_copies(dbp, agent_name=agent_dir.name, host=this_host)
                    )
    sqlite_summary: dict[str, Any] = {"sessions_inserted": 0, "sessions_updated": 0, "copies_added": 0}
    if sqlite_obs:
        sqlite_summary = register_session_copies_to_d26(
            sqlite_obs,
            d26_pg_url,
            managed_by=f"local_register_{this_host}",
            dry_run=dry_run,
            log=log,
        )

    fs_meta_summary: dict[str, Any] = {}
    if include_fs_metadata:
        fs_meta_summary = register_d26_fs_metadata_uids(d26_pg_url, dry_run=dry_run, log=log)

    return {
        "host": this_host,
        "synced_rules_loaded": len(synced_rules),
        "roots_scanned": roots_scanned,
        "files_scanned": files_scanned,
        "files_unchanged": files_unchanged,
        "archives_processed": int(archive_summary.get("archives_processed", 0)),
        "archives_skipped_known": int(archive_summary.get("archives_skipped_known", 0)),
        "archives_recognized_in_fs": int(archive_summary.get("archives_recognized_in_fs", 0)),
        "sessions_inserted": (
            int(archive_summary.get("sessions_inserted", 0))
            + root_ins
            + int(sqlite_summary.get("sessions_inserted", 0))
            + int(fs_meta_summary.get("sessions_inserted", 0))
        ),
        "sessions_updated": (
            int(archive_summary.get("sessions_updated", 0))
            + root_upd
            + int(sqlite_summary.get("sessions_updated", 0))
            + int(fs_meta_summary.get("sessions_updated", 0))
        ),
        "copies_added": (
            int(archive_summary.get("copies_added", 0))
            + root_copies
            + int(sqlite_summary.get("copies_added", 0))
            + int(fs_meta_summary.get("copies_added", 0))
        ),
        "links_inserted": (
            int(archive_summary.get("links_inserted", 0))
            + root_links
            + int(fs_meta_summary.get("links_inserted", 0))
        ),
        "dry_run": dry_run,
    }


_FM_KEY_VAL_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
_MANUS_DATE_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(.+)$")
_GENSPARK_URL_ID_RE = re.compile(
    r"https://www\.genspark\.ai/(?:agents\?id=|[a-z_]+/)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.I,
)
_GENSPARK_MD_UUID_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})[_ -]+(.+)\.md$",
    re.I,
)
_HTML_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.I | re.S)


def _parse_simple_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse lightweight YAML frontmatter from exported Markdown conversations without failing on unescaped quotes."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    end_idx = None
    for idx in range(1, min(len(lines), 40)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    meta: dict[str, str] = {}
    cur_key: str | None = None
    for ln in lines[1:end_idx]:
        m = _FM_KEY_VAL_RE.match(ln)
        if m:
            k = m.group(1).strip().lower()
            v = m.group(2).strip().strip('"').strip("'")
            meta[k] = v
            cur_key = k
        elif cur_key and ln.strip():
            meta[cur_key] = (meta[cur_key] + " " + ln.strip().strip('"').strip("'")).strip()
    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def _parse_manus_ts(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith(" UTC"):
        s = s[:-4].strip() + "+00:00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        s = s + "T00:00:00+00:00"
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?", s):
        s = s.replace(" ", "T") + "+00:00"
    return valid_session_time(s)


def _manus_obs_from_md(
    text: str,
    *,
    copy_key: str,
    file_size: int,
    source_root: str,
    folder_name: str = "",
    archive_uri: str | None = None,
    member_path: str | None = None,
    archive_mtime: datetime | None = None,
    fallback_mtime: datetime | None = None,
) -> dict[str, Any] | None:
    fm, body = _parse_simple_frontmatter(text)
    uid = fm.get("task_id") or fm.get("id")
    if not uid:
        return None
    title = _no_nul(first_line(fm.get("title") or "")) or None
    began = _parse_manus_ts(fm.get("created_at") or fm.get("date_created"))
    ended = _parse_manus_ts(fm.get("updated_at") or fm.get("date_last_activity"))
    if began is None and folder_name:
        m_dir = _MANUS_DATE_DIR_RE.match(folder_name)
        if m_dir:
            began = _parse_manus_ts(m_dir.group(1))
    if began is None:
        began = fallback_mtime or archive_mtime
    if ended is None:
        ended = began
    turns = len(re.findall(r"(?m)^###\s+(?:User|Assistant)\b", body))
    model = fm.get("model") or None
    return {
        "uid": str(uid).strip(),
        "harness": "manus",
        "parent_uid": None,
        "subagent": False,
        "copy_key": copy_key,
        "address": copy_key,
        "source": "manus_export",
        "source_root": source_root,
        "archive_uri": archive_uri,
        "member_path": member_path,
        "archive_mtime": _to_iso_utc(archive_mtime),
        "file_size": file_size,
        "lines": len(text.splitlines()),
        "turns": turns or None,
        "messages": turns or None,
        "began_at": began,
        "ended_at": ended,
        "title": title,
        "topic": title,
        "models": [model] if model else [],
        "relation": "copy",
    }


def _manus_obs_from_json_bytes(
    raw_bytes: bytes,
    *,
    copy_key_prefix: str,
    file_size: int,
    source_root: str,
    archive_uri: str | None = None,
    member_path: str | None = None,
    archive_mtime: datetime | None = None,
) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"), strict=False)
    except ValueError:
        return []
    tasks = data.get("tasks") if isinstance(data, Mapping) else (data if isinstance(data, list) else None)
    if not isinstance(tasks, list):
        return []
    out: list[dict[str, Any]] = []
    arc_iso = _to_iso_utc(archive_mtime)
    for t in tasks:
        if not isinstance(t, Mapping):
            continue
        uid = str(t.get("task_id") or t.get("id") or "").strip()
        if not uid:
            continue
        title = _no_nul(first_line(str(t.get("title") or ""))) or None
        began = _parse_manus_ts(t.get("created_at") or t.get("date_created")) or archive_mtime
        ended = _parse_manus_ts(t.get("updated_at") or t.get("date_last_activity")) or began
        model = str(t.get("model") or "").strip() or None
        out.append({
            "uid": uid,
            "harness": "manus",
            "parent_uid": None,
            "subagent": False,
            "copy_key": copy_key_prefix,
            "address": copy_key_prefix,
            "source": "manus_export",
            "source_root": source_root,
            "archive_uri": archive_uri,
            "member_path": member_path,
            "archive_mtime": arc_iso,
            "file_size": file_size,
            "began_at": began,
            "ended_at": ended,
            "title": title,
            "topic": title,
            "models": [model] if model else [],
            "relation": "copy",
        })
    return out


def collect_manus_copies(
    roots_or_archives: Sequence[str | Path],
    *,
    synced_rules: Sequence[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Collect metadata-only Manus task/session copies from local export folders (`conversation.md`, `manus*_export.json`) and `.zip` archives."""
    eff_rules = list(synced_rules) if synced_rules is not None else load_synced_location_rules(None)
    observations: list[dict[str, Any]] = []
    for raw_target in roots_or_archives:
        p = Path(raw_target)
        if not p.exists():
            continue
        if p.is_file() and p.suffix.lower() == ".zip":
            st = p.stat()
            arc_mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC)
            eff_uri = _canonical_copy_uri(p, synced_rules=eff_rules)
            with zipfile.ZipFile(p, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir() or info.file_size <= 0:
                        continue
                    mp = info.filename.replace("\\", "/").lstrip("/")
                    base = posixpath.basename(mp).lower()
                    if base == "conversation.md":
                        txt = zf.read(info).decode("utf-8", errors="replace")
                        obs = _manus_obs_from_md(
                            txt,
                            copy_key=f"{eff_uri}!{mp}",
                            file_size=int(info.file_size),
                            source_root=f"archive/{p.name}",
                            folder_name=posixpath.basename(posixpath.dirname(mp)),
                            archive_uri=eff_uri,
                            member_path=mp,
                            archive_mtime=arc_mtime,
                        )
                        if obs:
                            observations.append(obs)
                    elif base in ("manus_export.json", "manus_readonly_export.json"):
                        observations.extend(
                            _manus_obs_from_json_bytes(
                                zf.read(info),
                                copy_key_prefix=f"{eff_uri}!{mp}",
                                file_size=int(info.file_size),
                                source_root=f"archive/{p.name}",
                                archive_uri=eff_uri,
                                member_path=mp,
                                archive_mtime=arc_mtime,
                            )
                        )
            continue
        if p.is_dir():
            for fp in sorted(p.rglob("*")):
                if not fp.is_file():
                    continue
                low = fp.name.lower()
                if low == "conversation.md":
                    st = fp.stat()
                    txt = fp.read_text(encoding="utf-8", errors="replace")
                    obs = _manus_obs_from_md(
                        txt,
                        copy_key=_canonical_copy_uri(fp, synced_rules=eff_rules),
                        file_size=int(st.st_size),
                        source_root=p.name,
                        folder_name=fp.parent.name,
                        fallback_mtime=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                    )
                    if obs:
                        observations.append(obs)
                elif low in ("manus_export.json", "manus_readonly_export.json"):
                    st = fp.stat()
                    observations.extend(
                        _manus_obs_from_json_bytes(
                            fp.read_bytes(),
                            copy_key_prefix=_canonical_copy_uri(fp, synced_rules=eff_rules),
                            file_size=int(st.st_size),
                            source_root=p.name,
                            archive_mtime=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                        )
                    )
    return observations


def collect_genspark_copies(
    paths: Sequence[str | Path],
    *,
    synced_rules: Sequence[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Collect metadata-only GenSpark session copies from `genspark_full_*.json`, saved `.html` snapshots, and exported `.md` files."""
    eff_rules = list(synced_rules) if synced_rules is not None else load_synced_location_rules(None)
    observations: list[dict[str, Any]] = []
    files: list[Path] = []
    seen_files: set[str] = set()
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            continue
        cands = [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file())
        for fp in cands:
            rk = os.path.normcase(str(fp.resolve()))
            if rk not in seen_files:
                seen_files.add(rk)
                files.append(fp)

    for fp in files:
        low = fp.name.lower()
        st = fp.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC)
        ckey = _canonical_copy_uri(fp, synced_rules=eff_rules)
        if low.endswith(".json") and "genspark" in low:
            try:
                data = json.loads(fp.read_text(encoding="utf-8", errors="replace"), strict=False)
            except ValueError:
                continue
            convs = data.get("conversations") if isinstance(data, Mapping) else (data if isinstance(data, list) else None)
            if not isinstance(convs, list):
                continue
            for c in convs:
                if not isinstance(c, Mapping):
                    continue
                uid = str(c.get("id") or c.get("uuid") or "").strip()
                if not uid:
                    continue
                msgs = c.get("messages") if isinstance(c.get("messages"), list) else []
                times = [vt for vt in (valid_session_time(c.get("created_at")), valid_session_time(c.get("updated_at"))) if vt]
                for m in msgs:
                    if isinstance(m, Mapping):
                        vt = valid_session_time(m.get("timestamp") or m.get("created_at"))
                        if vt:
                            times.append(vt)
                title = _no_nul(first_line(str(c.get("title") or ""))) or None
                observations.append({
                    "uid": uid,
                    "harness": "genspark",
                    "parent_uid": None,
                    "subagent": False,
                    "copy_key": ckey,
                    "address": ckey,
                    "source": "genspark_export",
                    "source_root": fp.parent.name,
                    "file_size": int(st.st_size),
                    "lines": len(msgs) or None,
                    "turns": len(msgs) or None,
                    "messages": len(msgs) or None,
                    "began_at": min(times) if times else mtime,
                    "ended_at": max(times) if times else mtime,
                    "title": title,
                    "topic": title,
                    "models": [],
                    "relation": "copy",
                })
        elif low.endswith(".html") and "genspark" in low:
            head = fp.read_text(encoding="utf-8", errors="replace")[:16000]
            m_id = _GENSPARK_URL_ID_RE.search(head)
            if not m_id:
                continue
            uid = m_id.group(1).lower()
            m_t = _HTML_TITLE_RE.search(head)
            title = _no_nul(first_line(m_t.group(1) if m_t else fp.stem)) or None
            observations.append({
                "uid": uid,
                "harness": "genspark",
                "parent_uid": None,
                "subagent": False,
                "copy_key": ckey,
                "address": ckey,
                "source": "genspark_html",
                "source_root": fp.parent.name,
                "file_size": int(st.st_size),
                "began_at": mtime,
                "ended_at": mtime,
                "title": title,
                "topic": title,
                "models": [],
                "relation": "copy",
            })
        elif low.endswith(".md"):
            m_md = _GENSPARK_MD_UUID_RE.match(fp.name)
            if m_md:
                uid = m_md.group(1).lower()
                title = _no_nul(first_line(m_md.group(2).replace("_", " "))) or None
                observations.append({
                    "uid": uid,
                    "harness": "genspark",
                    "parent_uid": None,
                    "subagent": False,
                    "copy_key": ckey,
                    "address": ckey,
                    "source": "genspark_md",
                    "source_root": fp.parent.name,
                    "file_size": int(st.st_size),
                    "began_at": mtime,
                    "ended_at": mtime,
                    "title": title,
                    "topic": title,
                    "models": [],
                    "relation": "copy",
                })
    return observations


def collect_monica_copies(
    roots: Sequence[str | Path],
    *,
    synced_rules: Sequence[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Collect metadata-only Monica (`monica.im` / `ButterflyEffect.md`) session copies from Markdown YAML frontmatter."""
    eff_rules = list(synced_rules) if synced_rules is not None else load_synced_location_rules(None)
    observations: list[dict[str, Any]] = []
    for raw_root in roots:
        p = Path(raw_root)
        if not p.is_dir():
            continue
        for fp in sorted(p.glob("*.md")):
            if not fp.is_file():
                continue
            st = fp.stat()
            txt = fp.read_text(encoding="utf-8", errors="replace")
            fm, body = _parse_simple_frontmatter(txt)
            raw_cid = fm.get("conversation_id") or ""
            url = fm.get("url") or ""
            if not raw_cid and "monica.im" not in url.lower():
                continue
            uid = re.sub(r"^conv:", "", raw_cid, flags=re.I).strip()
            if not uid:
                continue
            title = _no_nul(first_line(fm.get("title") or "")) or None
            began = _parse_manus_ts(fm.get("date")) or valid_session_time(fm.get("exported_at")) or datetime.fromtimestamp(st.st_mtime, tz=UTC)
            ended = valid_session_time(fm.get("exported_at")) or began
            ckey = _canonical_copy_uri(fp, synced_rules=eff_rules)
            observations.append({
                "uid": uid,
                "harness": "monica",
                "parent_uid": None,
                "subagent": False,
                "copy_key": ckey,
                "address": ckey,
                "source": "monica_export",
                "source_root": p.name,
                "file_size": int(st.st_size),
                "lines": len(txt.splitlines()),
                "began_at": began,
                "ended_at": ended,
                "title": title,
                "topic": title,
                "models": [],
                "relation": "copy",
            })
    return observations
