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
    classify_archive_member,
    is_probable_llm_archive_uri,
    normalize_archive_uri,
    resolve_archive_uri_to_local_path,
    staged_archive_members,
)
from .registry import (
    cwd_from_path,
    first_line,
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


def _fast_scan_jsonl_copy(args: tuple[str, str, str]) -> dict[str, Any] | None:
    """Fast streaming metadata-only scanner for one `.jsonl` or `.jsonl.zst` session file (zero Record allocation)."""
    fp_str, source_label, sr_label = args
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

    canon_uri = _canonical_copy_uri(fp)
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


def _canonical_copy_uri(path_or_uri: str | Path) -> str:
    """Normalize local/NAS paths to canonical `smb://s1.karel.in/...` (for synced/NAS mounts) or `file://<host>/...`."""
    raw = str(path_or_uri).replace("\\", "/")
    low = raw.lower()
    if low.startswith("/mnt/s1/"):
        return "smb://s1.karel.in/" + raw[8:].lstrip("/")
    if low.startswith("d:/downloads/"):
        return "smb://s1.karel.in/Downloads/" + raw[13:].lstrip("/")
    if low.startswith("d:/sd.agents/"):
        return "smb://s1.karel.in/SD.agents/" + raw[13:].lstrip("/")
    canon, _ = normalize_archive_uri(raw)
    return canon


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
    eff_uri = _canonical_copy_uri(archive_uri or str(p))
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
    """Load already-registered `(copy_key_lower -> file_size)` and `archive_uri_lower` set from `d26.sessions`."""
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
                WHERE (coalesce(s.flags, 0) & %s) = 0
                """,
                (int(Flags.DELETED),),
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
        ckey = _canonical_copy_uri(fp).casefold()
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
                    copy_key=_canonical_copy_uri(fp),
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
        tasks = [(str(fp), source_label, sr_label) for fp in jsonl_files]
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


def register_session_copies_to_d26(
    observations: Iterable[Mapping[str, Any]],
    d26_pg_url: str,
    *,
    managed_by: str = "dagster26_register",
    dry_run: bool = False,
    log=print,
) -> dict[str, Any]:
    """Metadata-only batch upserter into `d26.sessions.sessions` (0x2001) and `d26.sessions.links` (`source_file`).

    Guarantees:
    - NEVER inserts, updates, or deletes rows in `sessions.messages` (0x2002).
    - NEVER modifies `Flags.RO` rows or resurrects `status='rejected'` / `Flags.DELETED` tombstones.
    - NEVER overwrites `canonical_source` or downgrades `copy_status` on already-imported sessions (`ready`/`conflict`/`live_stream`).
    - Records every discovered copy in `meta.files[copy_key]` with size/lines/messages/turns/span/archive_mtime so Alex
      can compare all copies before choosing which copy to import.
    """
    import psycopg2
    from psycopg2.extras import execute_values

    # Group incoming observations by normalized (harness, uid)
    grouped: dict[tuple[str | None, str], list[dict[str, Any]]] = defaultdict(list)
    uid_harnesses: dict[str, set[str]] = defaultdict(set)
    raw_list: list[dict[str, Any]] = []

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
        raw_list.append(item)
        if h:
            uid_harnesses[norm_uid].add(h)

    for item in raw_list:
        uid = item["uid"]
        h = item["harness"]
        if h is None and len(uid_harnesses.get(uid, ())) == 1:
            h = next(iter(uid_harnesses[uid]))
            item["harness"] = h
        grouped[(h, uid)].append(item)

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

    now_iso = datetime.now(UTC).isoformat()
    con = psycopg2.connect(d26_pg_url)
    sessions_inserted = 0
    sessions_updated = 0
    copies_added = 0
    links_inserted = 0
    skipped_rejected = 0
    skipped_ro = 0
    by_harness: dict[str, int] = defaultdict(int)

    try:
        with con.cursor() as cur:
            # 1. Load existing canonical sessions
            cur.execute(
                """
                SELECT id::text, meta->>'harness', meta->>'uid', flags, data, meta, status,
                       lower(span), upper(span), parent_id::text
                FROM ONLY sessions.sessions
                WHERE meta->>'uid' IS NOT NULL
                """
            )
            by_h_uid: dict[tuple[str | None, str], tuple[Any, ...]] = {}
            by_uid_any: dict[str, tuple[Any, ...]] = {}
            by_alias: dict[str, tuple[Any, ...]] = {}
            for rec in cur.fetchall():
                sid, h, u, fl, dt, mt, st, lo, hi, pid = rec
                hn = normalize_harness(h)
                un = str(u).lower()
                info = (str(sid), hn, str(u), int(fl or 0), dict(dt or {}), dict(mt or {}), st, lo, hi, pid)
                by_h_uid[(hn, un)] = info
                if un not in by_uid_any or hn is not None:
                    by_uid_any[un] = info
                for a in (mt or {}).get("aliases") or ():
                    by_alias[str(a).lower()] = info

            # 2. Load fs.files URI -> id lookup for `source_file` links (scoped to referenced URIs)
            candidate_uris: set[str] = set()
            for obs_list in grouped.values():
                for o in obs_list:
                    for u in (o.get("archive_uri"), o.get("copy_key"), o.get("address")):
                        if isinstance(u, str) and u and "!" not in u and "#" not in u:
                            candidate_uris.add(u.rstrip("/").lower())
            fs_id_by_uri: dict[str, str] = {}
            if candidate_uris:
                cur.execute(
                    """
                    SELECT lower(rtrim(meta->>'uri', '/')), id::text
                    FROM ONLY fs.files
                    WHERE lower(rtrim(meta->>'uri', '/')) = ANY(%s)
                      AND (coalesce(flags, 0) & %s) = 0
                    """,
                    (sorted(candidate_uris), int(Flags.DELETED)),
                )
                for u_low, fid in cur.fetchall():
                    if u_low and fid:
                        fs_id_by_uri[str(u_low)] = str(fid)

            # 3. Load existing source_file links
            cur.execute(
                """
                SELECT from_id::text, to_id::text
                FROM ONLY sessions.links
                WHERE type = 'source_file'
                """
            )
            existing_links: set[tuple[str, str]] = {(str(r[0]), str(r[1])) for r in cur.fetchall() if r[0] and r[1]}

            # First pass: resolve/mint persistent 0x2001 IDs
            id_by_h_uid: dict[tuple[str | None, str], str] = {k: v[0] for k, v in by_h_uid.items()}
            id_by_uid: dict[str, str] = {k: v[0] for k, v in by_uid_any.items()}
            resolved: list[tuple[str, str | None, str, tuple[Any, ...] | None, list[dict[str, Any]]]] = []

            for (h, uid), obs_list in sorted(grouped.items(), key=lambda kv: (kv[0][1], kv[0][0] or "")):
                hit = (
                    by_h_uid.get((h, uid))
                    or by_h_uid.get((None, uid))
                    or by_uid_any.get(uid)
                    or by_alias.get(uid)
                )
                if hit:
                    sid = hit[0]
                    canon_uid = hit[2]
                else:
                    sid = str(ShardUUID.create(Shard.SESSIONS_SESSIONS))
                    canon_uid = uid
                id_by_h_uid[(h, canon_uid.lower())] = sid
                id_by_uid.setdefault(canon_uid.lower(), sid)
                id_by_uid.setdefault(uid, sid)
                resolved.append((sid, h, canon_uid, hit, obs_list))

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
                        # Preserve existing 'canonical' / 'conflict' relation if already established
                        if prev_entry.get("relation") in ("canonical", "conflict", "identical", "prefix"):
                            clean_entry["relation"] = prev_entry["relation"]
                        merged_e = {**prev_entry, **clean_entry}
                        merged_e.pop("gone_at", None)
                        if merged_e != prev_entry:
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

                if not is_new and not changed_files and data_obj == old_data:
                    continue

                meta_obj = dict(rec["meta"])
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
                    old_flags,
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
                            parent_id = coalesce(sessions.sessions.parent_id, EXCLUDED.parent_id),
                            span = CASE
                                WHEN sessions.sessions.span IS NULL THEN EXCLUDED.span
                                WHEN EXCLUDED.span IS NULL THEN sessions.sessions.span
                                ELSE tstzrange(
                                    least(lower(sessions.sessions.span), lower(EXCLUDED.span)),
                                    greatest(upper(sessions.sessions.span), upper(EXCLUDED.span)),
                                    '[]'
                                )
                            END,
                            data = EXCLUDED.data,
                            meta = EXCLUDED.meta,
                            updated = now()
                        WHERE (sessions.sessions.flags & {int(READ_ONLY)}) = 0
                          AND sessions.sessions.status <> 'rejected'
                          AND (sessions.sessions.flags & {int(Flags.DELETED)}) = 0
                        """,
                        upsert_rows,
                        template="(%s::uuid, %s, %s, %s, %s, %s::uuid, %s::tstzrange, %s::jsonb, %s::jsonb, now())",
                        page_size=250,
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

                # Settle any waiting subagents whose parent was just registered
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
                con.commit()
    finally:
        con.close()

    summary = {
        "observations_in": len(raw_list),
        "unique_sessions_seen": len(grouped),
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
        f"obs={len(raw_list)} unique={len(grouped)} inserted={sessions_inserted} "
        f"updated={sessions_updated} copies_added={copies_added} links={links_inserted} "
        f"by_harness={summary['by_harness']}"
    )
    return summary


def register_d26_fs_archives_uids(
    d26_pg_url: str,
    *,
    extra_archives: Sequence[str | Path] = (),
    locations: Mapping[str, Any] | None = None,
    skip_known_archives: bool = True,
    dry_run: bool = False,
    log=print,
) -> dict[str, Any]:
    """Discover accessible LLM archives in `d26.fs.files` (+ `extra_archives`), recognize & register UIDs metadata-only.

    Also populates `data.recognized_datasets` / `data.archive_content` on newly inspected `d26.fs.files` archive rows
    when missing, closing the FileIndexer -> Session Manager handoff without importing any messages.
    """
    import psycopg2
    from ..fs.archive_recognition import recognize_archive_listing

    prefix_map = _build_archive_prefix_map(locations)
    this_host = socket.gethostname().split(".")[0].casefold()

    target_archives: dict[str, tuple[Path, str, str | None]] = {}

    with psycopg2.connect(d26_pg_url) as con:
        with con.cursor() as cur:
            cur.execute(
                """
                SELECT id::text, meta->>'uri', data->>'archive_indexed', data->'recognized_datasets'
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
            for fid, uri, arc_idx, rd in fs_archives:
                if not uri:
                    continue
                if any(pat.search(uri) for pat in ARCHIVE_NOISE_PATTERNS):
                    continue
                local_p = resolve_archive_uri_to_local_path(str(uri), prefix_map, this_host=this_host)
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
                            if rec_kinds:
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
                        target_archives[real_k] = (local_p, str(uri), str(fid))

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
        if ep.is_file() and detect_archive_format(ep.name):
            real_k = os.path.normcase(str(ep.resolve()))
            if real_k not in target_archives:
                canon_u = _canonical_copy_uri(ep)
                target_archives[real_k] = (ep, canon_u, None)

    known_archives: set[str] = set()
    if skip_known_archives:
        _, known_archives = load_registered_copy_signatures(d26_pg_url)

    all_obs: list[dict[str, Any]] = []
    archive_reports: list[dict[str, Any]] = []
    archives_skipped_known = 0
    for local_p, uri, fid in sorted(target_archives.values(), key=lambda t: t[1]):
        canon_arc = _canonical_copy_uri(uri or local_p).rstrip("/").casefold()
        if skip_known_archives and canon_arc in known_archives:
            archives_skipped_known += 1
            continue
        obs, st = collect_archive_uid_copies(local_p, archive_uri=uri, log=log)
        if fid:
            for o in obs:
                o["fs_file_id"] = fid
        all_obs.extend(obs)
        archive_reports.append(st)

    reg_summary = register_session_copies_to_d26(all_obs, d26_pg_url, dry_run=dry_run, log=log)
    return {
        "archives_processed": len(archive_reports),
        "archives_skipped_known": archives_skipped_known,
        "archives_recognized_in_fs": len(recognized_updates),
        "archive_reports": archive_reports,
        **reg_summary,
    }
