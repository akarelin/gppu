"""`statusline hook`: the one hook of Claude Code, Codex and Antigravity events.

Each event runs independent steps; a failing step is reported (stderr, exit 1) after the others ran:
- export: the transcript's complete lines past the byte last sent, parsed into turns, to `POST {api}/sessions/live-ingest`,
  offsets kept in `state.json` beside `task_state.json` (the `export_session.py` contract); with `--lake` and `--root`
  the log is also copied into the Lake where the Lake's save says.
- context: at SessionStart, UserPromptSubmit and Antigravity's first PreInvocation, `task_state.json` synced with d26 and
  `<ld-task-context>` injected, with `<ld-agent-identity>` for a persistent agent's session.
- clean: at SessionEnd with `--clean-empty`, after its export, a transcript nobody typed in is moved to the archive
  (`statusline clean`).
- quotas: Antigravity's quotas from its local hub (in the background, `statusline quotas`), and Codex `rate_limits` from its transcript, to
  `POST {api}/sessions/manager/quotas` at most once a minute (`statusline/quota_push.py`). Live-ingest bodies carry the
  session's token `usage` so far, with its 15-minute UTC `buckets`, and the last `rate_limits`.
Stdlib only: hooks fire on every prompt.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shlex
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from uuid import UUID, uuid5

from statusline.ld_task import (
    CLOSED_STATES, _EXCLUDED_LINK_STATUSES, _api_base, _is_open_task, _parse_ts, _state_file,
)
from statusline.quota_push import extract_codex_rate_limits, push_due, refresh_due
from statusline.task import (
    _strings, agents, api_call, canonical_session, find_agent, ingest_stub, load_json, normalize_session_ref, session_entry,
    session_state, update_session, work_display_id, work_summary, write_json,
)

EVENTS = ("SessionStart", "UserPromptSubmit", "PreInvocation", "PostInvocation", "PreCompact", "PostToolUse", "Stop",
          "StopFailure", "SubagentStop", "SessionEnd")
ENDS = ("SessionEnd", "SubagentStop")  # .. after these the session, or the subagent run, is completed
CONTEXT_EVENTS = ("SessionStart", "UserPromptSubmit", "PreInvocation")
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]+$")
BUFFER_SIZE = 65536
API_TIMEOUT = 25  # .. seconds the API may take with a part, inside the hook's 30
DEADLINE = 1  # .. no part is begun after this many seconds; what is left goes with the next event
CHUNK = 200  # .. turns per live-ingest call
CONTEXT_TIMEOUT = 6.0
CATALOG_TTL = 300.0
TASK_REFRESH = 45.0
MAX_ASSIGNED_SHOWN = 25
FLAG_STATUS_MASK = 28  # .. DELETED (4) | HIDDEN/new (8) | ARCHIVED (16)
CODEX_NAMESPACE = UUID("4936da84-fd80-59f2-90ef-1d5b9672ceb6")
CODEX_INSTRUCTIONS = "# AGENTS.md instructions"
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
AGY_SUBAGENT_RE = re.compile(
    r'You are running as a subagent,\s*invoked by a caller agent\s*\([^)]*?\bid:\s*"([0-9a-f-]{36})"', re.IGNORECASE)
AGY_SENDER_RE = re.compile(r"\bsender=([0-9a-f-]{36})(?![/\w-])", re.IGNORECASE)
AGY_CWD_RE = re.compile(r"^Command Working Directory:\s*(.+)$", re.MULTILINE)
# .. Agent/system notices and slash-command echoes never become typed user prompts.
CC_NOTICES = ("<task-notification>", "<teammate-message", "<cross-session-message", "<agent-message")
CC_INJECTED = ("Another Claude session sent a message", *CC_NOTICES, "<command-name>", "<command-message>", "<local-command-")
DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,", re.IGNORECASE)
NON_CODING_KINDS = frozenset({"pm", "architect", "business", "intake", "ux"})
NON_CODING_SLUGS = frozenset({"pm", "architect", "business-agent", "ld-intake", "ld-ux", "triage-agent"})
COMPACT_ORCHESTRATOR_SLUGS = frozenset({"ld-pm", "architect", "iot-pm", "infra-pm"})
NON_CODING_ROLES = ("project manager", "architect", "infrastructure manager", "smart home pm", "business operations", "chief of errors")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
CX_TOTAL_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens")
TOPIC_STOPWORDS = frozenset("""
the and for with that this from into onto about over under have has had was were are not but can could should would will
just now then also only more some all any each other please make add fix update create build check show use get set run try
let need want like look work task tasks session sessions project projects epic epics file files code support new
""".split())


class HookError(RuntimeError):
    pass


# region - hook input
def infer_cc_or_cx(transcript: str) -> str:
    """The transcript tells first: a Codex run started from Claude Code inherits its environment, and the other way round."""
    low = transcript.replace("\\", "/").lower()
    if "/.codex/" in low:
        return "cx"
    if "/.claude/" in low:
        return "cc"
    if transcript and Path(transcript).is_file() and (harness := head(Path(transcript))[0]):
        return harness
    env = os.environ
    return "cx" if env.get("CODEX_THREAD_ID") or env.get("CODEX_SANDBOX") or env.get("CODEX_HOME") else "cc"


def parse_input(hook: dict[str, Any]) -> dict[str, Any]:
    """`agy`, `harness`, `event`, `uid`, `cwd`, `transcript` of a hook payload (Antigravity's camelCase or the snake_case of the others)."""
    if "conversationId" in hook or "hookEventName" in hook or "transcriptPath" in hook:
        uid, _ = normalize_session_ref(str(hook.get("conversationId") or "").strip(), "agy")
        return {
            "agy": True,
            "harness": "agy",
            "event": str(hook.get("hookEventName") or "").strip(),
            "uid": uid,
            "cwd": str(hook.get("cwd") or (hook.get("workspacePaths") or [""])[0] or "").strip() or None,
            "transcript": str(hook.get("transcriptPath") or "").strip(),
        }
    transcript = str(hook.get("transcript_path") or "").strip()
    uid, _ = normalize_session_ref(str(hook.get("session_id") or "").strip())
    return {
        "agy": False,
        "harness": infer_cc_or_cx(transcript),
        "event": str(hook.get("hook_event_name") or "").strip(),
        "uid": uid,
        "cwd": str(hook.get("cwd") or "").strip() or None,
        "transcript": transcript,
    }
# endregion


# region - transcript: head, turns
def head(path: Path) -> tuple[str | None, datetime | None, bytes]:
    """The harness and the session's start from the log's first lines, and those lines, which the Lake reads to place the log.

    Codex writes session_meta and event_msg envelopes, Claude Code uuid-linked records, Antigravity step_index records;
    None for what they do not tell yet."""
    harness = start = None
    first = b""
    with path.open("rb") as f:
        for line in f:
            if harness and start or not line.endswith(b"\n"):
                break
            first += line
            if not line.strip():
                continue
            record = json.loads(line)
            if not harness:
                rtype = str(record.get("type") or "")
                if rtype in ("session_meta", "event_msg", "response_item"):
                    harness = "cx"
                elif record.get("uuid") or record.get("parentUuid"):
                    harness = "cc"
                elif "step_index" in record or rtype.upper() in ("USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE"):
                    harness = "agy"
            ts = record.get("timestamp") or record.get("created_at") or record.get("ts")
            if not start and ts:
                start = datetime.fromisoformat(str(ts)).astimezone()
    return harness, start, first


def extract_text(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    if isinstance(obj, list):
        out = []
        for item in obj:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                if str(item.get("type") or "").lower() in ("text", "input_text", "output_text") and item.get("text"):
                    out.append(str(item["text"]))
                elif isinstance(item.get("content"), str):
                    out.append(item["content"])
        return "\n".join(out).strip()
    if isinstance(obj, dict):
        for key in ("text", "content", "message"):
            if key in obj and (text := extract_text(obj[key])):
                return text
    return ""


def _attachment_from_uri(uri: str, *, kind: str = "image", media_type: str | None = None) -> dict[str, Any]:
    """Compact metadata for an image/media URI: keeps paths/URLs and replaces raw data: base64 blobs with media_type + byte_len."""
    out: dict[str, Any] = {"type": kind}
    if m := DATA_URI_RE.match(uri):
        out["media_type"] = media_type or m.group(1).lower()
        out["source_type"] = "base64"
        out["byte_len"] = (len(uri) - m.end()) * 3 // 4
        return out
    if media_type:
        out["media_type"] = media_type
    if uri:
        out["uri"] = uri
    return out


def extract_attachments(obj: Any) -> list[dict[str, Any]]:
    """Compact image/media attachment metadata from content blocks (CC/Codex) or media lists (AGY/Codex)."""
    if not isinstance(obj, list):
        return []
    out: list[dict[str, Any]] = []
    for item in obj:
        if isinstance(item, str) and item.strip():
            out.append(_attachment_from_uri(item.strip()))
            continue
        if not isinstance(item, dict):
            continue
        raw_type = str(item.get("type") or "").strip().lower()
        if raw_type in ("text", "input_text", "output_text", "thinking", "tool_use", "tool_result"):
            continue
        mime = str(item.get("media_type") or item.get("mime_type") or "").strip().lower()
        src = item.get("source") if isinstance(item.get("source"), dict) else {}
        if not mime and src.get("media_type"):
            mime = str(src["media_type"]).strip().lower()
        is_media_type = (
            raw_type in ("image", "input_image", "output_image", "image_url", "document", "audio", "video", "file")
            or raw_type.startswith("image_")
            or raw_type.endswith("_image")
        )
        if not is_media_type and not (mime or item.get("uri") or item.get("image_url")):
            continue
        kind = (
            "image" if ("image" in raw_type or mime.startswith("image/"))
            else "audio" if (raw_type == "audio" or mime.startswith("audio/"))
            else "video" if (raw_type == "video" or mime.startswith("video/"))
            else (raw_type or "media")
        )
        raw_url = item.get("image_url")
        if isinstance(raw_url, dict):
            raw_url = raw_url.get("url")
        uri = str(raw_url or item.get("uri") or item.get("url") or src.get("url") or src.get("uri") or "").strip()
        if uri:
            meta = _attachment_from_uri(uri, kind=kind, media_type=mime or None)
        else:
            meta = {"type": kind}
            if mime:
                meta["media_type"] = mime
            if src.get("type"):
                meta["source_type"] = str(src["type"])
            if isinstance(src.get("data"), str) and src["data"]:
                meta["byte_len"] = len(src["data"]) * 3 // 4
        if name := str(item.get("filename") or item.get("name") or "").strip():
            meta["name"] = name
        out.append(meta)
    return out


def is_codex_preamble(text: str) -> bool:
    return text.lstrip().startswith(CODEX_INSTRUCTIONS)


def codex_uid(session_id: str, rec: dict, line_no: int) -> str:
    pos = rec.get("ordinal") if rec.get("ordinal") is not None else line_no
    return str(uuid5(CODEX_NAMESPACE, f"{session_id}/{pos}"))


def cc_queued(rec: dict) -> dict:
    """A prompt a person typed while the session worked is stored as an attachment; returned as the user record it is."""
    att = rec.get("attachment")
    origin = att.get("origin") if isinstance(att, dict) else None
    if (
        rec.get("type") == "attachment"
        and isinstance(att, dict)
        and att.get("type") == "queued_command"
        and isinstance(origin, dict)
        and origin.get("kind") == "human"
    ):
        prompt = att.get("prompt")
        if not extract_text(prompt).lstrip().startswith(CC_NOTICES):
            return {**rec, "type": "user", "origin": origin, "message": {"role": "user", "content": prompt}}
    return rec


def cc_turn(rec: dict) -> dict:
    """Role of a Claude Code record: its transcript files tool results, skill bodies, summaries and notifications under `user` too."""
    role = str(rec.get("type") or "").lower()
    if role != "user":
        return {"role": role}
    msg = rec.get("message") or {}
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return {"role": "tool_result"}
    origin = rec.get("origin")
    origin_kind = origin.get("kind") if isinstance(origin, dict) else None
    text = extract_text(content).lstrip()
    if (
        rec.get("isMeta")
        or rec.get("isCompactSummary")
        or origin_kind not in (None, "human")
        or text.startswith(CC_NOTICES)
        or (origin_kind is None and text.startswith(CC_INJECTED))
    ):
        return {"role": "system"}
    # .. A prompt sent by a script (`claude -p`) is a user turn nobody typed.
    return {"role": "user"} if rec.get("promptSource") == "sdk" else {"role": "user", "turn": "prompt"}


def add_usage(usage: dict[str, Any], model: Any, *counts: Any, ts: Any = None) -> None:
    """`counts` (USAGE_KEYS order) added to `usage`'s totals and to its `by_model` row of `model`, and, when the record has
    a timestamp, to the same rows of its 15-minute UTC bucket in `usage["buckets"]` (`YYYY-MM-DDTHH:MMZ`)."""
    counts = tuple(max(0, int(c or 0)) for c in counts)
    if not any(counts):
        return
    row = usage.setdefault("by_model", {}).setdefault(str(model or "unknown"), dict.fromkeys(USAGE_KEYS, 0))
    for key, n in zip(USAGE_KEYS, counts):
        row[key] += n
        usage[key] = usage.get(key, 0) + n
    if t := _parse_ts(ts):  # .. no timestamp: the totals only
        key = datetime.fromtimestamp(t - t % 900, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        add_usage(usage.setdefault("buckets", {}).setdefault(key, {}), model, *counts)


def merge_usage(total: dict[str, Any], more: dict[str, Any]) -> dict[str, Any]:
    """`more` added to `total` in a new dict; `total` is left as it was."""
    out = {**total, "by_model": {m: dict(r) for m, r in (total.get("by_model") or {}).items()}}
    if total.get("buckets") or more.get("buckets"):
        out["buckets"] = {k: merge_usage(b, {}) for k, b in (total.get("buckets") or {}).items()}
        for key, bucket in (more.get("buckets") or {}).items():
            out["buckets"][key] = merge_usage(out["buckets"].get(key) or {}, bucket)
    for model, row in (more.get("by_model") or {}).items():
        add_usage(out, model, *(row.get(k) for k in USAGE_KEYS))
    return out if out["by_model"] else {}


def parse_turns(harness: str, session_id: str, records: list[tuple[dict, int, int]], *, cx_has_resp_user: bool = False,
                cx_has_resp_asst: bool = False, agy_seen_user: bool = False, usage_cursor: dict | None = None) -> tuple[list[tuple[dict, int, int]], dict]:
    """`(turns, hints)` of `(record, end_byte, line_no)` records, without duplicating Codex envelopes.

    `hints["usage"]` holds the records' tokens; `usage_cursor` carries what the next records need from these: the Codex
    model and running total (its token_count events repeat totals, so only the growth counts) and the id of the last
    Claude Code message counted (one response is written as a record per content block, each with the same usage).
    `hints["rate_limits"]` is the last Codex `rate_limits` seen."""
    cwd = title = last_ts = parent_uid = rate_limits = None
    subagent = False
    seen_user = agy_seen_user
    has_user, has_asst = cx_has_resp_user, cx_has_resp_asst
    asst_ids: set[str] = set()
    asst_texts: set[str] = set()
    usage: dict[str, Any] = {}
    cursor = dict(usage_cursor or {})
    for rec, _, _ in records:
        ts = rec.get("timestamp") or rec.get("ts") or rec.get("created_at")
        if isinstance(ts, str) and ts.strip():
            last_ts = ts.strip()
        rtype = str(rec.get("type") or "")
        if harness == "agy" and rtype.upper() == "USER_INPUT":
            seen_user = True
        elif harness == "agy" and rtype.upper() == "SYSTEM_MESSAGE":
            text = extract_text(rec.get("content") or "")
            if m := AGY_SUBAGENT_RE.search(text):
                cand = m.group(1).lower()
                if cand != session_id.lower():
                    subagent, parent_uid = True, cand
            elif (m := AGY_SENDER_RE.search(text)) and (
                "<original_task>" in text or (not seen_user and "[Message]" in text)
            ):
                cand = m.group(1).lower()
                if cand != session_id.lower():
                    subagent, parent_uid = True, cand
            if (m := AGY_CWD_RE.search(text)) and m.group(1).strip():
                cwd = m.group(1).strip()
        elif harness == "agy" and rtype.upper() == "PLANNER_RESPONSE":
            add_usage(usage, rec.get("model"), *(rec.get(k) for k in USAGE_KEYS), ts=ts)
        elif harness == "cc":
            if rec.get("cwd"):
                cwd = str(rec["cwd"])
            if rtype.lower() in ("custom-title", "ai-title", "agent-name"):
                value = rec.get("customTitle") or rec.get("aiTitle") or rec.get("agentName")
                if value and str(value).strip():
                    title = str(value).strip()
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            repeat = bool(msg.get("id")) and msg.get("id") == cursor.get("cc_message")
            if rtype == "assistant" and isinstance(u := msg.get("usage"), dict) and not repeat:
                cursor["cc_message"] = msg.get("id")
                add_usage(usage, msg.get("model"), u.get("input_tokens"), u.get("output_tokens"),
                          u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens"), ts=ts)
        elif harness == "cx":
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rtype in ("session_meta", "turn_context") and payload.get("model"):
                cursor["cx_model"] = str(payload["model"])
            if rtype == "event_msg" and payload.get("type") == "token_count":
                if isinstance(payload.get("rate_limits"), dict):
                    rate_limits = payload["rate_limits"]
                total = (payload.get("info") or {}).get("total_token_usage")
                if isinstance(total, dict):
                    now = {k: int(total.get(k) or 0) for k in CX_TOTAL_KEYS}
                    before = cursor.get("cx_total") or {}
                    if any(now[k] < int(before.get(k) or 0) for k in CX_TOTAL_KEYS):
                        before = {}  # .. the running total restarted
                    d = {k: now[k] - int(before.get(k) or 0) for k in CX_TOTAL_KEYS}
                    cursor["cx_total"] = now
                    # .. OpenAI's input_tokens include the cached ones; here input is the uncached part, as Anthropic counts it
                    add_usage(usage, cursor.get("cx_model"), d["input_tokens"] - d["cached_input_tokens"], d["output_tokens"],
                              d["cached_input_tokens"], 0, ts=ts)
            if rtype == "session_meta" and payload.get("cwd"):
                cwd = str(payload["cwd"])
            elif rtype == "response_item" and payload.get("type") in (None, "message"):
                role = str(payload.get("role") or "").lower()
                if role == "user":
                    has_user = True
                elif role == "assistant":
                    has_asst = True
                    if payload.get("id"):
                        asst_ids.add(str(payload["id"]))
                    if text := extract_text(payload.get("content")):
                        asst_texts.add(text[:200])

    turns: list[tuple[dict, int, int]] = []

    def add(turn: dict, text: str, ts: Any, end: int, line_no: int, uid: str,
            attachments: list[dict[str, Any]] | None = None) -> None:
        item: dict[str, Any] = {**turn, "content": text[:12000], "ts": ts, "line_no": line_no, "uid": uid}
        if attachments:
            item["attachments"] = attachments
        turns.append((item, end, line_no))

    for rec, end, line_no in records:
        ts = rec.get("timestamp") or rec.get("ts") or rec.get("created_at")
        if harness == "agy":
            rtype = str(rec.get("type") or "").upper()
            step = rec.get("step_index")
            uid = str(rec.get("id") or (f"agy:step:{step}" if step is not None else f"agy:{line_no}"))
            if rtype == "USER_INPUT":
                text = extract_text(rec.get("content") or rec.get("parts") or rec.get("message") or "")
                m = USER_REQ_RE.search(text)
                text = m.group(1).strip() if m else re.sub(r"</?USER_REQUEST>", "", text, flags=re.IGNORECASE).strip()
                attachments = extract_attachments(rec.get("media") or rec.get("attachments") or rec.get("parts"))
                if text or attachments:
                    add({"role": "user"}, text, ts, end, line_no, uid, attachments)
            elif rtype == "PLANNER_RESPONSE":
                if text := extract_text(rec.get("content") or rec.get("response") or rec.get("parts") or rec.get("text") or ""):
                    add({"role": "assistant"}, text, ts, end, line_no, uid)
        elif harness == "cc":
            rec = cc_queued(rec)
            if str(rec.get("type") or "").lower() in ("user", "assistant"):
                msg = rec.get("message") or {}
                content = msg.get("content") if isinstance(msg, dict) else msg
                text = extract_text(content)
                attachments = extract_attachments(content)
                if text or attachments:
                    add(cc_turn(rec), text, ts, end, line_no, str(rec.get("uuid") or f"cc:{line_no}"), attachments)
        elif harness == "cx":
            rtype = str(rec.get("type") or "").lower()
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rtype == "response_item" and payload.get("type") in (None, "message"):
                role = str(payload.get("role") or "").lower()
                text = extract_text(payload.get("content"))
                attachments = extract_attachments(payload.get("content"))
                if role in ("user", "assistant") and (text or attachments) and not (role == "user" and is_codex_preamble(text)):
                    add({"role": role}, text, ts, end, line_no, codex_uid(session_id, rec, line_no), attachments)
            elif rtype == "event_msg":
                ptype = str(payload.get("type") or "").lower()
                if ptype == "user_message" and not has_user and (payload.get("message") or payload.get("images") or payload.get("local_images")):
                    text = extract_text(payload.get("message"))
                    attachments = extract_attachments(payload.get("images") or payload.get("local_images"))
                    if (text or attachments) and not is_codex_preamble(text):
                        add({"role": "user"}, text, ts, end, line_no, codex_uid(session_id, rec, line_no), attachments)
                elif ptype == "agent_message" and not has_asst and payload.get("message"):
                    if text := extract_text(payload["message"]):
                        add({"role": "assistant"}, text, ts, end, line_no, codex_uid(session_id, rec, line_no))
                elif ptype == "item_completed":
                    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
                    itype = str(item.get("type") or "").lower()
                    item_id = str(item.get("id") or "")
                    text = extract_text(item.get("content") or item.get("text"))
                    attachments = extract_attachments(item.get("content"))
                    if itype == "usermessage" and not has_user and (text or attachments) and not is_codex_preamble(text):
                        add({"role": "user"}, text, ts, end, line_no, item_id or codex_uid(session_id, rec, line_no), attachments)
                    elif itype == "agentmessage" and text and not (
                        (item_id and item_id in asst_ids)
                        or (has_asst and item_id.startswith("msg_"))
                        or (has_asst and text[:200] in asst_texts)
                    ):
                        add({"role": "assistant"}, text, ts, end, line_no, item_id or codex_uid(session_id, rec, line_no))
    return turns, {"cwd": cwd, "title": title, "last_ts": last_ts, "subagent": subagent, "parent_uid": parent_uid,
                   "cx_has_resp_user": has_user, "cx_has_resp_asst": has_asst, "agy_seen_user": seen_user,
                   "usage": usage, "rate_limits": rate_limits, "usage_cursor": cursor}
# endregion


# region - export
def copy(source: Path, destination: Path) -> None:
    """The Lake's copy grown by the log's bytes past its length. A copy longer than the log, which its harness rewrote
    shorter, is kept beside a new one. The bytes go at their own offset, so hooks copying one session at once agree."""
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
    destination.parent.mkdir(parents=True, exist_ok=True)
    out = os.open(destination, flags)
    try:
        if os.fstat(out).st_size > source.stat().st_size:
            os.close(out)
            try:
                destination.rename(destination.with_name(f"{destination.name}.{datetime.now():%y%m%d-%H%M%S}"))
            except FileNotFoundError:
                pass  # .. a hook copying the same session at once kept it already
            out = os.open(destination, flags)
        at = os.fstat(out).st_size
        with open(source, "rb") as src:
            src.seek(at)
            os.lseek(out, at, os.SEEK_SET)
            while chunk := src.read(BUFFER_SIZE):
                os.write(out, chunk)
        os.fsync(out)
    finally:
        os.close(out)


def save(lake: str, root: str, transcript: Path, first: bytes) -> None:
    """The log saved to the Lake: the Lake reads its first lines and answers where the copy goes below `root`; the copy is
    grown there and the Lake indexes it."""
    placed = api_call(lake, "POST", "/?" + urlencode({"name": transcript.name, "copy": ""}), first, timeout=API_TIMEOUT)
    copy(transcript, Path(os.path.expanduser(root)) / placed["path"])
    api_call(lake, "POST", "/" + placed["uri"], b"", timeout=API_TIMEOUT)


def send(api: str, harness: str, session_id: str, transcript: Path, ended: bool, *, cwd_hint: str | None = None,
         subagent: bool = False, parent_uid: str | None = None, deadline: float = DEADLINE) -> None:
    """The transcript's turns appended since the byte last sent, to live-ingest; the byte is kept in `state.json`.

    `deadline` 0 replays from the top (live-ingest deduplicates); a log shorter than the byte, or not ending a line
    there, was rewritten by its harness and is read again from the top."""
    state_path = _state_file().parent / "state.json"
    key = os.path.normcase(str(transcript))
    prev = load_json(state_path).get(key) or {}
    restarted = deadline == 0
    at = 0 if restarted else int(prev.get("bytes") or 0)
    line_no = 0 if restarted else int(prev.get("lines") or 0)
    if at > transcript.stat().st_size:
        at, line_no, restarted = 0, 0, True
    elif at:
        with transcript.open("rb") as f:
            f.seek(at - 1)
            if f.read(1) != b"\n":
                at, line_no, restarted = 0, 0, True

    records: list[tuple[dict, int, int]] = []
    with transcript.open("rb") as f:
        f.seek(at)
        for raw in f:
            if not raw.endswith(b"\n"):
                break
            at += len(raw)
            if not raw.strip():
                continue
            line_no += 1
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue  # .. a line the harness broke (a crash mid-write) is not a turn; the lines after it are
            if isinstance(rec, dict):
                records.append((rec, at, line_no))

    session_id, _ = normalize_session_ref(session_id, harness)
    prev_cursor = {} if restarted else prev.get("usage_cursor") or {}
    turns, hints = parse_turns(harness, session_id, records,
                               cx_has_resp_user=not restarted and bool(prev.get("cx_has_resp_user")),
                               cx_has_resp_asst=not restarted and bool(prev.get("cx_has_resp_asst")),
                               agy_seen_user=not restarted and bool(prev.get("agy_seen_user")),
                               usage_cursor=prev_cursor)
    # .. usage is the session's total so far, so a replay or a retried part never adds twice; tool-only steps without
    # .. text turns still push usage/subagent/parent updates so subagent token totals and parentage stay live in d26
    prev_usage = {} if restarted else prev.get("usage") or {}
    usage = merge_usage(prev_usage, hints["usage"])
    tally = {k: v for k, v in (("usage", usage), ("rate_limits", hints["rate_limits"])) if v}
    cwd = hints["cwd"] or cwd_hint or prev.get("cwd")
    title = hints["title"] or prev.get("title")
    last_ts = hints["last_ts"] or prev.get("last_ts")
    subagent = bool(subagent or hints["subagent"] or prev.get("subagent"))
    parent_uid = parent_uid or hints["parent_uid"] or prev.get("parent_uid")
    base: dict[str, Any] = {"harness": harness, "session_uid": session_id, "title": title,
                            "host": platform.node().split(".")[0].lower(), "cwd": cwd, "source_path": str(transcript),
                            "subagent": subagent, "source": "hook"}
    if parent_uid:
        base["parent_uid"] = parent_uid

    committed_bytes, committed_lines = at, line_no
    began = time.monotonic()
    meta_changed = bool(
        hints["usage"]
        or (subagent and not prev.get("subagent"))
        or (parent_uid and parent_uid != prev.get("parent_uid"))
    )
    if turns:
        for idx in range(0, len(turns), CHUNK):
            if idx and deadline and time.monotonic() - began > deadline:
                break
            chunk = turns[idx:idx + CHUNK]
            last = idx + CHUNK >= len(turns)
            api_call(api, "POST", "/sessions/live-ingest",
                     {**base, "status": "completed" if ended and last else "active", "messages": [t[0] for t in chunk],
                      **(tally if last else {})},
                     timeout=API_TIMEOUT)
            committed_bytes, committed_lines = (at, line_no) if last else (chunk[-1][1], chunk[-1][2])
    elif ended or (hints["title"] and hints["title"] != prev.get("title")) or meta_changed:
        body = {**base, "status": "completed" if ended else "active", "messages": [], **tally}
        if last_ts and (ended or last_ts != prev.get("last_ts")):
            body["ended_at"] = last_ts
        api_call(api, "POST", "/sessions/live-ingest", body, timeout=API_TIMEOUT)

    cursor = hints["usage_cursor"]
    if committed_bytes < at:  # .. the deadline left lines for the next event: their tokens are counted then
        sent = parse_turns(harness, session_id, [r for r in records if r[1] <= committed_bytes],
                           agy_seen_user=not restarted and bool(prev.get("agy_seen_user")),
                           usage_cursor=prev_cursor)[1]
        usage, cursor = merge_usage(prev_usage, sent["usage"]), sent["usage_cursor"]

    # .. Re-read right before writing so concurrent hooks of other sessions are kept.
    state = load_json(state_path)
    state[key] = {"bytes": committed_bytes, "lines": committed_lines, "cwd": cwd, "title": title, "last_ts": last_ts,
                  "subagent": subagent, "parent_uid": parent_uid,
                  "cx_has_resp_user": hints["cx_has_resp_user"], "cx_has_resp_asst": hints["cx_has_resp_asst"],
                  "agy_seen_user": hints["agy_seen_user"],
                  "usage": usage, "usage_cursor": cursor}
    write_json(state_path, state)
    if hints["rate_limits"]:
        push_due("openai", extract_codex_rate_limits, hints["rate_limits"], api_url=api)


def export(p: dict[str, Any], hook: dict[str, Any], args: argparse.Namespace) -> None:
    """The event's transcript sent to Linked Data, and to the Lake with `--lake` and `--root`; nothing when it tells no session yet."""
    event = p["event"]
    if not p["agy"] and event == "SessionStart" and hook.get("source") != "resume":
        return
    run = event == "SubagentStop" and not p["agy"]  # .. a subagent run is a session of its own, its log its own
    session_id = str(hook.get("agent_id") or "") if run else p["uid"]
    transcript = Path(str(hook.get("agent_transcript_path") or "") if run else p["transcript"])
    if not SESSION_ID.match(session_id):
        raise HookError("hook input has an invalid session_id or agent_id")
    if not transcript.name:
        if p["agy"]:
            return
        raise HookError("hook input has no transcript_path or agent_transcript_path")
    if args.wait_for_transcript:
        # .. The first lines Claude Code writes tell neither the harness nor the start: wait for those that do.
        until = time.monotonic() + args.wait_for_transcript
        while time.monotonic() < until and not (transcript.is_file() and all(head(transcript)[:2])):
            time.sleep(0.05)
    if not transcript.is_file():
        return  # .. nothing written yet: the next event sends it
    harness, start, first = head(transcript)
    if p["agy"] and not harness:
        harness = "agy"
    if not harness or (not start and not p["agy"]):
        return  # .. no line tells a session yet: the next event sends it
    try:
        parent_uid = str(hook.get("session_id") or "").strip() if run else None
        send(args.api, harness, session_id, transcript, event in ENDS, cwd_hint=p["cwd"], subagent=run,
             parent_uid=parent_uid if parent_uid != session_id else None, deadline=args.deadline)
    finally:  # .. the Lake's copy whatever Linked Data answers; a subagent run's only when asked for
        if args.lake and args.root and (not run or args.copy_subagents):
            save(args.lake, args.root, transcript, first)
# endregion


# region - context: task_state.json synced with d26, <ld-task-context>
def sync_current_work(entry: dict[str, Any], tasks: list[dict[str, Any]], assigned: list[dict[str, Any]],
                      remote: dict[str, Any] | None) -> tuple[str | None, list[str], dict[str, Any] | None]:
    """The session's current task, `(active_work_id, active_work_ids, current_work)`.

    A newer local choice (written by `statusline task`) stays while open; d26's wins otherwise; closed in d26 clears it.
    With no current task in d26 there is none: a linked task never stands in for it. Without a fresh d26 answer the local
    choice is kept while open."""
    known = {w["id"]: w for w in (work_summary(t) for t in tasks + assigned) if w}
    if remote and remote["current_work"]:
        known[remote["current_work"]["id"]] = remote["current_work"]
    local_cw = work_summary(entry.get("current_work"))
    local_id = str(entry.get("active_work_id") or "").strip() or (local_cw["id"] if local_cw else None)
    local_ts = _parse_ts(entry.get("current_work_updated_at"))
    local_work = known.get(local_id) if local_id else None
    local_state = str((local_work or local_cw or {}).get("work_state") or "").lower()
    local_link = str((local_work or {}).get("link_status") or "active").lower()
    local_open = bool(local_id) and local_state not in CLOSED_STATES and local_link not in _EXCLUDED_LINK_STATUSES
    local_work = local_work or local_cw

    if not (remote and remote["has_current_work"]):
        return (local_id, [local_id], local_work) if local_open else (None, [], None)
    rem_id = str(remote["current_work_id"] or "").strip() or None
    rem_work = remote["current_work"] or (known.get(rem_id) if rem_id else None)
    rem_ts = _parse_ts(remote["current_work_updated_at"]) or _parse_ts((rem_work or {}).get("work_updated"))
    if rem_id and str((rem_work or {}).get("work_state") or "").lower() not in CLOSED_STATES:
        if local_open and local_id != rem_id and local_ts > 0 and rem_ts > 0 and local_ts > rem_ts:
            return local_id, [local_id], local_work
        return rem_id, [rem_id], rem_work
    if rem_id is None and local_open and local_ts > 0 and (
            (rem_ts > 0 and local_ts > rem_ts) or (rem_ts == 0 and time.time() - local_ts <= 15.0)):
        return local_id, [local_id], local_work
    return None, [], None


def approved_active(item: dict[str, Any]) -> bool:
    return str(item.get("status") or "active").lower() == "active" and (int(item.get("flags") or 0) & FLAG_STATUS_MASK) == 0


def assigned_tasks(api: str, slug: str) -> list[dict[str, Any]]:
    """Open tasks assigned to a persistent agent (`GET /pm/work?assignee=`), epics and projects left out."""
    data = api_call(api, "GET", "/pm/work?" + urlencode({"assignee": slug, "status": "active", "limit": 200}), timeout=CONTEXT_TIMEOUT)
    rows = []
    for it in data.get("items") or []:
        state = str(it.get("work_state") or "active").lower()
        if not it.get("id") or str(it.get("type") or "task").lower() in ("epic", "project") or not approved_active(it) or state in CLOSED_STATES:
            continue
        title = it.get("display_name") or it.get("title") or str(it["id"])
        code = str(it.get("code") or it.get("work_code") or "").strip().upper()
        rows.append({
            "id": str(it["id"]), **({"code": code} if code else {}), "title": title, "path": it.get("path") or title, "work_state": state,
            "kind": it.get("kind") or "", "link_status": "active", "work_updated": it.get("updated") or it.get("work_updated"),
            "assignee": it.get("assignee") or slug, "assignee_type": it.get("assignee_type") or "agent",
            "waiting_on": it.get("waiting_on") or "", "blocker_reason": it.get("blocker_reason") or "",
        })
    return rows


def pm_roadmap(api: str, slug: str) -> dict[str, Any] | None:
    """Fetch persisted PM priority roadmap + live active dev queue for `slug` from d26 (AGENT-624)."""
    if not slug:
        return None
    try:
        res = api_call(api, "GET", f"/pm/roadmap?agent={quote(slug)}", timeout=CONTEXT_TIMEOUT)
    except Exception:
        return None
    if not isinstance(res, dict):
        return None
    if not res.get("has_persisted_roadmap") and not res.get("active_dev_queue"):
        return None
    return res


def roadmap_block(roadmap: dict[str, Any] | None) -> str:
    if not isinstance(roadmap, dict):
        return ""
    md = str(roadmap.get("context_markdown") or "").strip()
    if not md:
        return ""
    slug = str(roadmap.get("agent") or "pm")
    conf = str(roadmap.get("confirmed_at") or "").strip()
    conf_attr = f' confirmed_at="{conf}"' if conf else ""
    return f'<ld-pm-roadmap agent="{slug}"{conf_attr}>\n{md}\n</ld-pm-roadmap>'


def export_claude_session_id(harness: str, event: str, session_uid: str) -> bool:
    """Export `CLAUDE_SESSION_ID` into Claude Code's `CLAUDE_ENV_FILE` on `SessionStart`."""
    if harness != "cc" or event != "SessionStart" or not session_uid:
        return False
    env_file = str(os.environ.get("CLAUDE_ENV_FILE") or "").strip()
    if not env_file:
        return False
    line = f"export CLAUDE_SESSION_ID={shlex.quote(session_uid)}\n"
    path = Path(env_file)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""
        if line.strip() in (ln.strip() for ln in existing.splitlines()):
            return True
        with path.open("a", encoding="utf-8") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write(line)
        return True
    except OSError:
        return False


def _task_recency_key(item: dict[str, Any]) -> tuple[float, str]:
    ts = (
        _parse_ts(
            item.get("updated")
            or item.get("work_updated")
            or item.get("effective_end")
            or item.get("ended_at")
            or item.get("created")
        )
        or 0.0
    )
    path = str(item.get("path") or item.get("display_name") or item.get("id") or "").lower()
    return (-ts, path)


def catalog(api: str) -> dict[str, Any]:
    """Active Epics/Projects and open tasks offered to an unbound session, cached for CATALOG_TTL seconds."""
    path = _state_file().parent / "catalog_cache.json"
    cached = load_json(path)
    if cached and cached.get("v") == 2 and time.time() - float(cached.get("fetched_at") or 0) < CATALOG_TTL:
        return cached
    items = api_call(api, "GET", "/pm/work?status=active&type=epic,project&limit=500", timeout=CONTEXT_TIMEOUT).get("items") or []
    containers = sorted(
        ({"id": it["id"], **({"code": str(it["code"]).strip().upper()} if it.get("code") else {}),
          "type": it["type"], "path": it.get("path") or it.get("display_name") or it["id"]}
         for it in items if it.get("id") and it.get("type") in ("epic", "project") and approved_active(it)),
        key=lambda r: str(r["path"]).lower())
    tasks = [it for it in items if it.get("type") not in ("epic", "project")]
    if not tasks:
        tasks = [it for it in api_call(api, "GET", "/pm/work?status=active&limit=200", timeout=CONTEXT_TIMEOUT).get("items") or []
                 if it.get("type") not in ("epic", "project")]
    eligible_tasks = [
        it for it in tasks
        if it.get("id") and approved_active(it) and str(it.get("work_state") or "active").lower() not in CLOSED_STATES
    ]
    eligible_tasks.sort(key=_task_recency_key)
    open_tasks = [
        {
            "id": it["id"],
            **({"code": str(it["code"]).strip().upper()} if it.get("code") else {}),
            "path": it.get("path") or it.get("display_name") or it["id"],
            "work_state": it.get("work_state") or it.get("status") or "active",
            "assignee": it.get("assignee") or "unassigned",
            "updated": it.get("updated") or it.get("work_updated") or it.get("effective_end") or it.get("ended_at") or it.get("created"),
        }
        for it in eligible_tasks
    ]
    fresh = {"v": 2, "fetched_at": time.time(), "containers": containers, "open_tasks": open_tasks[:25]}
    write_json(path, fresh)
    return fresh


def topic_tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{2,}", text.lower()) if w not in TOPIC_STOPWORDS}


def looks_like_topic_switch(prompt: str, open_tasks: list[dict[str, Any]]) -> bool:
    """A substantive prompt sharing no topic word with any open bound task."""
    if len(prompt) < 18 or not open_tasks:
        return False
    words = topic_tokens(prompt)
    bound = set().union(*(topic_tokens(f"{t.get('path') or ''} {t.get('title') or ''}") for t in open_tasks))
    return len(words) >= 2 and bool(bound) and words.isdisjoint(bound)


def latest_prompt(hook: dict[str, Any], p: dict[str, Any]) -> str:
    """The user's latest prompt, from the payload or the tail of an Antigravity transcript."""
    for key in ("prompt", "userPrompt", "user_prompt", "message", "input", "text"):
        if isinstance(hook.get(key), str) and hook[key].strip():
            return hook[key].strip()
    path = Path(p["transcript"]) if p["agy"] and p["transcript"] else None
    if not path or not path.is_file():
        return ""
    seek = max(path.stat().st_size - 131072, 0)
    with path.open("rb") as f:
        f.seek(seek)
        tail = f.read().decode("utf-8", errors="ignore").splitlines()
    for line in reversed(tail[1:] if seek else tail):  # .. a seek lands inside a line
        if '"USER_INPUT"' in line and (rec := json.loads(line)).get("type") == "USER_INPUT":
            content = str(rec.get("content") or "")
            m = USER_REQ_RE.search(content)
            return (m.group(1) if m else content).strip()
    return ""


def task_cli() -> str:
    """How an agent runs `statusline task` on this host: this binary, home-relative. The POSIX launcher execs a cached
    copy, so the installed path is the one it exports; a Windows onefile binary is `sys.executable` itself."""
    if getattr(sys, "frozen", False):
        exe = Path(os.environ.get("STATUSLINE_EXE") or sys.executable).absolute()
        home = Path.home()
        return f"{'~/' + exe.relative_to(home).as_posix() if exe.is_relative_to(home) else exe.as_posix()} task"
    return f"{Path(sys.executable).as_posix()} -m statusline task"


def is_non_coding(agent: dict[str, Any]) -> bool:
    slug = str(agent.get("slug") or "").lower()
    return (agent.get("can_edit_code") is False or agent.get("kind") in NON_CODING_KINDS or slug.endswith("-pm")
            or slug in NON_CODING_SLUGS or any(m in str(agent.get("role") or "").lower() for m in NON_CODING_ROLES))


def delegates(agent: dict[str, Any], items: list[dict[str, Any]]) -> list[str]:
    """Who a non-coding agent hands code to: declared delegates, else dev/ops agents its description names, else of its domain."""
    slug = str(agent.get("slug") or "").lower()
    explicit = _strings(agent.get("delegate")) + _strings(agent.get("delegates"))
    if explicit:
        return list(dict.fromkeys(d for d in explicit if d.lower() != slug))
    desc = str(agent.get("description") or "").lower()
    domain = str(agent.get("domain") or "").lower()
    named, same_domain = [], []
    for other in items:
        oslug = str(other.get("slug") or "")
        if not oslug or oslug.lower() == slug or other.get("enabled") is False or other.get("kind") not in ("dev", "ops"):
            continue
        if re.search(rf"(?<![a-z0-9_-]){re.escape(oslug.lower())}(?![a-z0-9_-])", desc):
            named.append(oslug)
        elif domain and str(other.get("domain") or "").lower() == domain:
            same_domain.append(oslug)
    return list(dict.fromkeys(named or same_domain))


def compact_identity_block(agent: dict[str, Any], items: list[dict[str, Any]]) -> str:
    """Compact (<1 KB total context) identity header for persistent voice/orchestrator agents."""
    slug = str(agent.get("slug") or "")
    role = str(agent.get("role") or agent.get("kind") or "persistent agent")
    domain = str(agent.get("domain") or "Platform")
    harness = str(agent.get("harness") or "agy").lower()
    prompt_path = (
        f"~/.gemini/config/agents/{slug}.md"
        if harness in ("agy", "antigravity", "")
        else (str(agent.get("prompt_path") or "") or f"~/.gemini/config/agents/{slug}.md")
    )
    names = delegates(agent, items)
    to = ", ".join(f"`{d}`" for d in names) if names else "your domain dev/ops subagent"
    lines = [
        f'<ld-agent-identity slug="{slug}" role="{role}" domain="{domain}" prompt_path="{prompt_path}">',
        f"Persistent orchestrator `{slug}` ({role} | {domain}). Read `{prompt_path}` immediately after compaction; never reconstruct rules or tasks from summaries.",
        f"HARD BOUNDARY: Never edit code or deploy inline; delegate execution to {to} via `send_message`/d26. Own full `{domain}` domain.",
        "</ld-agent-identity>",
    ]
    return "\n".join(lines)


def identity_block(agent: dict[str, Any], items: list[dict[str, Any]]) -> str:
    slug = str(agent.get("slug") or "")
    role = str(agent.get("role") or agent.get("kind") or "persistent agent")
    domain = str(agent.get("domain") or "Platform")
    desc = str(agent.get("description") or "")
    harness = str(agent.get("harness") or "agy").lower()
    prompt_path = f"~/.gemini/config/agents/{slug}.md" if harness in ("agy", "antigravity", "") else (str(agent.get("prompt_path") or "") or f"~/.gemini/config/agents/{slug}.md")
    lines = [
        f'<ld-agent-identity slug="{slug}" role="{role}" domain="{domain}" prompt_path="{prompt_path}">',
        f"You are persistent agent `{slug}` ({agent.get('display_name') or slug}) — Role: {role} | Domain: {domain}.",
    ]
    if desc:
        lines.append(f"Full scope: {desc}")
    lines += [
        f"Canonical prompt: `{prompt_path}`.",
        f"COMPACTION RECOVERY (MANDATORY): Whenever prior context was compacted, summarized, or feels incomplete, immediately "
        f"read `{prompt_path}` before answering or acting. Never reconstruct your identity, rules, or active task list from "
        f"compacted chat summaries.",
    ]
    if is_non_coding(agent):
        names = delegates(agent, items)
        to = ", ".join(f"`{d}`" for d in names) if names else "the domain dev/ops subagent"
        lines += [
            "HARD ROLE BOUNDARIES (MANDATORY):",
            "- NEVER edit repository code, patch files, or run deployments inline in this session.",
            f"- ALWAYS delegate code edits, implementation, and deployments to {to} (reuse the active subagent via "
            f"`send_message` or assign/dispatch via `d26` instead of executing inline).",
            f"- NEVER narrow your scope to a single sub-project or recent topic; your ownership spans your full declared domain (`{domain}`) across all projects.",
        ]
        if slug.lower() == "business-agent":
            lines.append(
                "- Always ground your task inventory via live `GET /ld/v1/pm/work?assignee=business-agent` separating `status=active` "
                "from `status=new`/`flags=8` (never present `project_resurface` stubs as active business projects), "
                "and run a fresh live `GET /ld/v1/health` probe before claiming any API outage.")
    else:
        lines.append(f"ROLE BOUNDARIES (MANDATORY): Maintain full ownership across your declared domain (`{domain}`); never "
                     f"narrow scope to a single sub-project, and report live-verified results back to your supervising PM.")
    lines.append("</ld-agent-identity>")
    return "\n".join(lines)


def context_text(*, session_uid: str, session_id: str | None, harness: str, tasks: list[dict[str, Any]], cat: dict[str, Any],
                 topic_switch: bool, agent: dict[str, Any] | None, items: list[dict[str, Any]], assigned: list[dict[str, Any]],
                 current: dict[str, Any] | None = None, roadmap: dict[str, Any] | None = None) -> str:
    cli = task_cli()
    sid = session_id or session_uid
    tag = f'<ld-task-context session_uid="{session_uid}" session_id="{sid}" harness="{harness}"'
    footer = "Refer to tasks by sequential code (e.g. AGENT-649) and plain title in visible chat; keep raw UUIDs inside CLI/API calls only."
    ld_hint = (
        "Linked Data first: query the `linked-data` MCP tools (`ld_fs_search`, `ld_text_search`, `ld_sessions_list`, "
        "`ld_photos_lookup`, `ld_api_discover`, `ld_api_get`) or `https://api.karel.in/ld/v1/*` before brute-force "
        "`.md`/session disk globs or ad-hoc SQL."
    )
    containers = [f"  - [{c.get('type', 'project')}] {work_display_id(c)}  {c['path']}" for c in cat.get("containers") or []]
    rm_xml = roadmap_block(roadmap)

    def _task_ref(t: dict[str, Any]) -> str:
        code = str(t.get("code") or t.get("work_code") or "").strip().upper()
        label = t.get("path") or t.get("title") or t.get("id")
        if code:
            return f"{code} — {label}"
        return f"{label} (id={t.get('id')})"

    def listed(rows: list[dict[str, Any]]) -> list[str]:
        out_rows: list[str] = []
        for t in rows:
            code = str(t.get("code") or t.get("work_code") or "").strip().upper()
            label = t.get("path") or t.get("title") or t.get("id")
            wstate = t.get("work_state") or "active"
            if code:
                out_rows.append(f"- {code}: {label} (work_state={wstate})")
            else:
                out_rows.append(f"- {label} (id={t['id']}, work_state={wstate})")
        return out_rows

    if agent:
        slug = agent["slug"]
        open_assigned = [t for t in assigned if _is_open_task(t)]
        if str(slug).lower() in COMPACT_ORCHESTRATOR_SLUGS:
            parts = [
                f'{tag} state="{"bound" if current else "agent"}" agent="{slug}">',
                compact_identity_block(agent, items),
            ]
            if rm_xml:
                parts.append(rm_xml)
            if current:
                parts.append(f"Current task: {_task_ref(current)}")
            parts.append(
                f"Tasks: query `GET /ld/v1/pm/work?assignee={slug}&status=active` or `{cli}` (`roadmap` updates priorities). "
                f"Keep raw UUIDs out of visible chat."
            )
            parts.append("</ld-task-context>")
            return "\n".join(parts)
        parts = [f'{tag} state="{"bound" if open_assigned else "agent"}" agent="{slug}">', identity_block(agent, items)]
        if rm_xml:
            parts.append(rm_xml)
        if current:
            parts.append(f"Current session task: {_task_ref(current)}")
        else:
            parts.append(f"Current session task: none — run `{cli} register|switch --session {session_uid} --work <task-id>` "
                         f"when starting a task so the status line shows it.")
        if open_assigned:
            parts.append(f"Assigned active task(s) for `{slug}` (live from d26, status=active only):")
            parts += listed(open_assigned[:MAX_ASSIGNED_SHOWN])
            if len(open_assigned) > MAX_ASSIGNED_SHOWN:
                parts.append(f"  (+{len(open_assigned) - MAX_ASSIGNED_SHOWN} more — query `GET /ld/v1/pm/work?assignee={slug}&status=active&limit=100` for the full live list)")
        else:
            parts.append(f"No open active tasks currently assigned to `{slug}` in d26; query `GET /ld/v1/pm/work?assignee={slug}&status=active` to verify live.")
        parts += [
            f"Manage tasks via `{cli}` (`search`, `get`, `create`, `update`, `register`, `file`; use `handoff` ONLY for genuine human decisions on Alex-requested tasks — NEVER assign internal work, self-inflicted fixes, deploy coordination, or gratuitous validation to Alex) or `linked-data` MCP `pm_*` / `/ld/v1/pm/work`. {footer}",
            "</ld-task-context>",
        ]
        return "\n".join(parts)

    open_linked = [t for t in tasks if _is_open_task(t)]
    if current:  # .. the session's current task leads the list
        open_linked.sort(key=lambda t: t.get("id") != current.get("id"))
    if open_linked:
        parts = [f'{tag} state="bound">', "Active Linked Data task(s):", *listed(open_linked[:5])]
        if topic_switch:
            parts.append(
                f"POSSIBLE TOPIC SWITCH: The user's latest prompt does not match the active task(s) above. "
                f"Search existing tasks FIRST (`{cli} search \"<keywords>\" --include-proposed` or `linked-data` MCP `pm_task_search`), "
                f"then link/register (`{cli} register --session {session_uid} --work <CODE>` or `--title \"<2-4 word goal>\" --parent <PROJECT-CODE> "
                f"--kind feature|problem|chore|experiment`) if existing work stays open/handed off, or switch "
                f"(`{cli} switch --session {session_uid} ...`) if moving on.")
            if containers:
                parts += ["Active Projects/Epics:", *containers]
        else:
            parts.append(
                f"If this request starts a different deliverable, search FIRST (`{cli} search \"<keywords>\" --include-proposed` or `linked-data` MCP `pm_task_search`), "
                f"then switch/register (2-4 word goal-first title): `{cli} register|switch --session {session_uid} ...` (or `linked-data` MCP `pm_session_link`/`pm_task_create`). "
                f"When pausing/completing: `{cli} update <CODE> --state suspended|completed --outcome paused|closed --outcome-summary \"...\"` and "
                f"`{cli} file --work <CODE> --session {session_uid} --path <file> --changed` (or `pm_task_update`/`pm_file_link`).")
        parts.append(ld_hint)
        return "\n".join([*parts, footer, "</ld-task-context>"])

    closed = [t for t in tasks if not _is_open_task(t)]
    parts = [f'{tag} state="unbound">',
             "This live session is registered in Linked Data (`d26`), with no open task linked yet."]
    if closed:
        parts.append("Completed earlier in this session: " + ", ".join(f"{work_display_id(t)} {t.get('title') or ''} ({t.get('work_state')})".strip() for t in closed[:3]))
    parts += [
        "Action:",
        f"- ALWAYS search existing tasks first (`{cli} search \"<keywords>\" --include-proposed` or `linked-data` MCP `pm_task_search`) before creating a new task so you never create duplicates.",
        f"- If the request clearly belongs to an open task or active Project below, link/create now via `{cli} register --session "
        f"{session_uid} --work <CODE>` or `--title \"<2-4 word goal>\" --parent <PROJECT-CODE> --kind "
        f"feature|problem|breakfix|chore|experiment|plan|idea|question|ongoing` (or `linked-data` MCP `pm_session_link`/`pm_task_create`), "
        f"and state `Task: Epic › Project › Task` once.",
        "- If the task or project is ambiguous or brand-new, ask Alex what task/project this session is about before or alongside starting.",
        f"- For a quick one-off Q&A with no tracked deliverable, silence reminders with `{cli} ignore --session {session_uid}`.",
        f"- {ld_hint}",
    ]
    if containers:
        parts += ["Active Projects/Epics:", *containers]
    task_lines = [f"  - {work_display_id(t)} [{t.get('work_state', 'active')} | {t.get('assignee', 'unassigned')}]  {t['path']}" for t in (cat.get("open_tasks") or [])[:15]]
    if task_lines:
        parts += ["Open Active Tasks:", *task_lines]
    return "\n".join([*parts, footer, "</ld-task-context>"])


def context(p: dict[str, Any], hook: dict[str, Any], api: str) -> str | None:
    """The session's entry in `task_state.json` synced with d26, and the `<ld-task-context>` text to inject."""
    event, uid = p["event"], p["uid"]
    export_claude_session_id(p["harness"], event, uid)
    if event not in CONTEXT_EVENTS or not uid:
        return None
    entry = session_entry(uid)
    if p["agy"] and event == "PreInvocation" and hook.get("invocationNum") not in (None, 0) and entry.get("context_injected_at"):
        return None
    items = agents(api, timeout=CONTEXT_TIMEOUT)
    sid = str(entry.get("session_id") or "")
    agent = find_agent(items, uid, sid)
    if entry.get("ignored") and event != "SessionStart" and not agent:
        return None
    now = time.time()
    if not sid:
        sess = canonical_session(api, uid)
        sid = str(sess["id"]) if sess else ingest_stub(api, p["harness"], uid, p["cwd"], p["transcript"])
        agent = agent or find_agent(items, uid, sid)

    tasks = entry.get("tasks") or []
    last_checked = float(entry.get("last_checked_at") or 0)
    remote = None
    if event == "SessionStart" or not tasks or now - last_checked > TASK_REFRESH:
        remote = session_state(api, sid)
        sid, tasks, last_checked = remote["session_id"], remote["tasks"], now
    slug = agent["slug"] if agent else None
    assigned = (entry.get("assigned_tasks") or []) if agent else []
    assigned_checked = float(entry.get("assigned_tasks_checked_at") or 0) if agent else 0.0
    if agent and (event == "SessionStart" or entry.get("agent_slug") != slug or "assigned_tasks" not in entry or now - assigned_checked > TASK_REFRESH):
        assigned, assigned_checked = assigned_tasks(api, slug), now

    roadmap = entry.get("pm_roadmap") if agent and entry.get("agent_slug") == slug else None
    roadmap_checked = float(entry.get("pm_roadmap_checked_at") or 0) if agent else 0.0
    if agent and (is_non_coding(agent) or str(slug).lower() in COMPACT_ORCHESTRATOR_SLUGS):
        if event == "SessionStart" or entry.get("agent_slug") != slug or "pm_roadmap" not in entry or now - roadmap_checked > max(TASK_REFRESH, 120):
            roadmap, roadmap_checked = pm_roadmap(api, slug), now

    active_id, active_ids, current = sync_current_work(entry, tasks, assigned, remote)
    open_tasks = [t for t in tasks if _is_open_task(t)]
    topic_switch = not agent and bool(open_tasks) and looks_like_topic_switch(latest_prompt(hook, p), open_tasks)
    cat = catalog(api) if not agent and (not open_tasks or topic_switch) else {}
    cw_updated = entry.get("current_work_updated_at")
    if remote and remote["has_current_work"] and remote.get("current_work_id") and active_id != entry.get("active_work_id"):
        cw_updated = _parse_ts(remote["current_work_updated_at"]) or now
    update_session(uid, {
        "session_id": sid or None,
        "harness": p["harness"],
        "cwd": p["cwd"] or entry.get("cwd"),
        "agent_slug": slug,
        "active_work_id": active_id,
        "active_work_ids": active_ids,
        "current_work": current,
        "current_work_updated_at": cw_updated,
        "tasks": tasks,
        "assigned_tasks": assigned,
        "assigned_tasks_checked_at": assigned_checked,
        "pm_roadmap": roadmap,
        "pm_roadmap_checked_at": roadmap_checked,
        "last_checked_at": max(last_checked, assigned_checked),
        "context_injected_at": now,
    })
    return context_text(session_uid=uid, session_id=sid or None, harness=p["harness"], tasks=tasks, cat=cat,
                        topic_switch=topic_switch, agent=agent, items=items, assigned=assigned, current=current, roadmap=roadmap)


def hook_output(p: dict[str, Any], text: str | None) -> dict[str, Any]:
    if not text:
        return {}
    if p["agy"]:
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": p["event"], "additionalContext": text}}
# endregion


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="statusline hook", description="One hook for Claude Code, Codex and Antigravity: "
                                 "transcript export to Linked Data, task context, task_state.json sync, empty-session cleanup.")
    ap.add_argument("--api", help="Linked Data API base URL (default: LD_API, else the gppu configuration)")
    ap.add_argument("--lake", help="The Lake's API: with --root the log is also copied into the Lake")
    ap.add_argument("--root", help="The Lake on this host")
    ap.add_argument("--copy-subagents", action="store_true", help="Copy a subagent run's log to the Lake too")
    ap.add_argument("--wait-for-transcript", type=int, help="Seconds to wait for the log to tell its harness and start")
    ap.add_argument("--deadline", type=float, default=DEADLINE, help="Seconds after which no new part is begun; 0 sends every line")
    ap.add_argument("--clean-empty", action="store_true", help="At SessionEnd, archive the transcript when nobody typed in it")
    ap.add_argument("--state-dir", help="Directory of task_state.json and state.json (default: LD_TASK_STATE_DIR, else the user cache)")
    return ap


def main(argv: list[str]) -> None:
    args = build_parser().parse_args(argv)
    if args.state_dir:
        os.environ["LD_TASK_STATE_DIR"] = args.state_dir
    errors: list[str] = []
    try:
        args.api = (args.api or _api_base() or "").rstrip("/")
        if not args.api:
            raise HookError("no Linked Data API: pass --api, set LD_API, or configure ld_api in gppu")
        raw = sys.stdin.read().lstrip("\ufeff")
        if not raw.strip():
            raise HookError("hook input is empty")
        hook = json.loads(raw)
        p = parse_input(hook)
        if p["event"] not in EVENTS:
            raise HookError(f"unsupported hook event {p['event']!r}")
    except Exception as exc:
        print(f"statusline hook: {exc}", file=sys.stderr)
        sys.exit(1)

    text = None
    try:
        export(p, hook, args)
    except Exception as exc:
        errors.append(f"export: {exc}")
    try:
        text = context(p, hook, args.api)
    except Exception as exc:
        errors.append(f"context: {exc}")
    if p["agy"]:
        try:
            refresh_due(args.api)
        except Exception as exc:
            errors.append(f"quotas: {exc}")
    transcript = Path(p["transcript"])
    if args.clean_empty and p["event"] == "SessionEnd" and transcript.is_file() and not errors:
        from statusline.clean import archive_ended  # .. after the export, so Linked Data has every line first
        try:
            archive_ended(p["harness"], transcript)
        except Exception as exc:
            errors.append(f"clean: {exc}")
    print(json.dumps(hook_output(p, text)))
    if errors:
        print("statusline hook: " + "; ".join(errors), file=sys.stderr)
        sys.exit(1)
