"""Persistent stdlib JSON cache for status line data (transcripts read incrementally from a byte offset + TTL)."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

CACHE_DIR = Path.home() / ".cache" / "statusline"
# region - SCHEMA
# .. Bump when the meaning of a cached count changes: entries accumulate from a byte
# .. offset, so a parser fix cannot correct totals already stored under the old key.
# .. v9: classify AGY read_file/view_file on SKILL.md as Skill and normalize default_api: tool names.
# endregion
SCHEMA = "v9"
_MISS = object()


def _cache_dir() -> Path:
    override = os.environ.get("STATUSLINE_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return CACHE_DIR


def _entry_path(key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return _cache_dir() / f"{digest}.json"


def _cache_get(key: str) -> Any:
    path = _entry_path(key)
    try:
        raw = path.read_text(encoding="utf-8")
        obj = json.loads(raw)
    except (OSError, ValueError):
        return _MISS
    if not isinstance(obj, dict) or "v" not in obj:
        return _MISS
    exp = obj.get("exp")
    if exp is not None and time.time() >= exp:
        return _MISS
    return obj["v"]


def _cache_set(key: str, value: Any, ttl: float = 86400) -> None:
    target = _entry_path(key)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        exp = (time.time() + ttl) if ttl else None
        payload = json.dumps({"exp": exp, "v": value}, ensure_ascii=False)
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(3):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.015 * (attempt + 1))
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return


def cached(key: str, ttl: float, fn):
    """fn()'s result, cached on disk as JSON for ttl seconds."""
    # .. The key carries SCHEMA: an older status line writes its own entry shape to the same cache folder.
    full_key = f"{SCHEMA}:{key}"
    hit = _cache_get(full_key)
    if hit is not _MISS:
        return hit
    data = fn()
    _cache_set(full_key, data, ttl=ttl)
    return data


def _new_counts():
    return {"user": 0, "assistant": 0, "input": 0, "output": 0,
            "cache_read": 0, "cache_create": 0, "compactions": 0, "errors": 0}


def _new_meta():
    return {"version": "", "cwd": "", "branch": "", "first_ts": "", "last_ts": ""}


def _is_user_prompt(msg):
    """True when a type=user entry carries typed text rather than a tool result.

    Every tool result is recorded as a user-role message, so counting entries by
    type alone reports tool traffic, not turns.
    """
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") != "tool_result" for b in content)
    return False


def _parse_from_offset(path, offset):
    """Parse the complete JSONL lines after byte offset: (tools, counts, meta, new_offset).

    new_offset is just past the last newline, so a line Claude Code is still writing is read next time.
    """
    tools = Counter()
    counts = _new_counts()
    meta = _new_meta()
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n") + 1
    for line in data[:end].splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            # .. a line a crashed writer left truncated; the lines after it still count
            continue
        if not isinstance(e, dict):
            continue
        t = e.get("type")
        # .. any line's time: the session starts with its first line, attachments before the first prompt
        if ts := (e.get("timestamp") or e.get("created_at") or ""):
            meta["first_ts"] = meta["first_ts"] or ts
            meta["last_ts"] = ts
        if t in ("user", "system") and e.get("isMeta") and not meta["version"]:
            meta.update(version=e.get("version", ""), cwd=e.get("cwd", ""), branch=e.get("gitBranch", ""))
        msg = e.get("message")
        if t == "USER_INPUT":
            counts["user"] += 1
        elif t == "PLANNER_RESPONSE":
            counts["assistant"] += 1
            tcs = e.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict) or not tc.get("name"):
                        continue
                    tname = str(tc["name"]).removeprefix("default_api:")
                    if tname in ("read_file", "view_file"):
                        args = tc.get("args")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except ValueError:
                                args = None
                        if isinstance(args, dict):
                            raw_path = str(
                                args.get("Path") or args.get("path") or args.get("AbsolutePath") or ""
                            ).strip().strip('"').strip("'")
                            if raw_path.lower().endswith("skill.md"):
                                tname = "Skill"
                    tools[tname] += 1
            counts["input"] += int(e.get("input_tokens") or 0)
            counts["output"] += int(e.get("output_tokens") or 0)
            counts["cache_read"] += int(e.get("cache_read_tokens") or 0)
            counts["cache_create"] += int(e.get("cache_write_tokens") or 0)
        elif t == "user" and not e.get("isMeta") and _is_user_prompt(msg):
            counts["user"] += 1
        elif t == "assistant":
            counts["assistant"] += 1
            if isinstance(msg, dict):
                for block in msg.get("content", []):
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") in ("tool_use", "server_tool_use"):
                        tools[block.get("name", "?")] += 1
                    elif block.get("type") == "text" and block.get("text", "").startswith(("Error:", "❌")):
                        counts["errors"] += 1
                u = msg.get("usage", {})
                counts["input"] += u.get("input_tokens", 0)
                counts["output"] += u.get("output_tokens", 0)
                counts["cache_read"] += u.get("cache_read_input_tokens", 0)
                counts["cache_create"] += u.get("cache_creation_input_tokens", 0)
        if e.get("subtype") == "compact_boundary":
            counts["compactions"] += 1
    return dict(tools), counts, meta, offset + end


def _merge_counts(a, b):
    return {k: a.get(k, 0) + b.get(k, 0) for k in _new_counts()}


def _merge_meta(a, b):
    """Merge meta: keep earliest first_ts, latest last_ts, first non-empty values."""
    return {
        "version": a["version"] or b["version"],
        "cwd": a["cwd"] or b["cwd"],
        "branch": a["branch"] or b["branch"],
        "first_ts": min(a["first_ts"] or "Z", b["first_ts"] or "Z").rstrip("Z"),
        "last_ts": max(a["last_ts"], b["last_ts"]),
    }


def _read_session_raw(path):
    """Read the transcript and its subagents, returning JSON-serializable state."""
    subagents_dir = Path(str(path).removesuffix(".jsonl")) / "subagents"
    subagents = list(subagents_dir.glob("*.jsonl")) if subagents_dir.is_dir() else []

    tools, counts, meta = Counter(), _new_counts(), _new_meta()
    for fpath in [Path(path), *subagents]:
        # region - per-file entries
        # .. No expiration (ttl=0). A file that grew is read from the stored offset;
        # .. one smaller than the offset was rewritten and is read again from the start.
        # endregion
        size = fpath.stat().st_size
        file_key = f"jsonl:{SCHEMA}:{fpath}"
        entry = _cache_get(file_key)
        if entry is _MISS or not isinstance(entry, dict) or entry.get("offset", 0) > size:
            entry = None
        if not entry or entry["offset"] < size:
            entry = entry or {"offset": 0, "tools": {}, "counts": _new_counts(), "meta": _new_meta()}
            new_tools, new_counts, new_meta, new_offset = _parse_from_offset(fpath, entry["offset"])
            entry = {
                "offset": new_offset,
                "tools": dict(Counter(entry["tools"]) + Counter(new_tools)),
                "counts": _merge_counts(entry["counts"], new_counts),
                "meta": _merge_meta(entry["meta"], new_meta),
            }
            _cache_set(file_key, entry, ttl=0)
        tools.update(entry["tools"])
        counts = _merge_counts(counts, entry["counts"])
        meta = _merge_meta(meta, entry["meta"])
    return {"tools": dict(tools), "counts": counts, "meta": meta, "subagents": len(subagents)}


def _read_session(path):
    """Read the transcript and its subagents, each file only from where the last read stopped."""
    raw = _read_session_raw(path)
    return Counter(raw["tools"]), raw["counts"], raw["meta"], raw["subagents"]


def agy_transcript_path(session_id: str, explicit_path: str = "") -> str:
    """Resolve an AGY `transcript.jsonl` path from explicit `transcript_path` or `brain/<session_id>/...`."""
    if explicit_path:
        p = Path(explicit_path).expanduser()
        if p.is_file():
            return str(p)
    sid = str(session_id or "").strip()
    if not sid:
        return ""
    brain_override = os.environ.get("AGY_BRAIN_DIR", "").strip()
    brain_root = Path(brain_override).expanduser() if brain_override else (Path.home() / ".gemini" / "antigravity-cli" / "brain")
    candidate = brain_root / sid / ".system_generated" / "logs" / "transcript.jsonl"
    return str(candidate) if candidate.is_file() else ""


def transcript_stats_cached(path, ttl):
    """The transcript's counts, read again at most once per ttl seconds.

    Returns (Counter of tools, counts dict, meta dict, subagent_count).
    """
    if not path or not Path(path).is_file():
        return Counter(), _new_counts(), _new_meta(), 0
    raw = cached(f"session:{SCHEMA}:{path}", ttl, lambda: _read_session_raw(path))
    return Counter(raw["tools"]), raw["counts"], raw["meta"], raw["subagents"]
