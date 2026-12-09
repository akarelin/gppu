"""JSONL session reprocessor (`gppu.sessions.repro`): junk removal, dictation/typo cleanup,
message categorization, specification extraction, and cross-platform + fuzzy working-folder consolidation.

Operates directly on harness transcript `.jsonl` files (Claude Code, Codex, Antigravity, OpenClaw,
Hermes, Gemini CLI) so models grepping transcripts see cleaned text, category tags, and consolidated
working folders without harness junk:
- Removes junk lines (`/exit`, `/clear`, `/compact`, `<local-command-caveat>`, `<command-name>`,
  `<local-command-stdout>`, automated probes, etc.) while preserving `parentUuid`/`leafUuid` chains
  (Claude Code) and sequential `ordinal` numbering (paginated Codex).
- Fixes typos and voice-dictation errors directly in Alex's user message text.
- Tags each surviving human message with `"repro": {"v": ..., "category": ..., "changed": ...}`
  using Alex's five categories: `spec`, `correction`, `question` (`question/thinking`), `decision`,
  and `steering`.
- Consolidates session working folders across Mac/PC/WSL + Claude path slugs and flags/relocates
  wrong-place sessions in a trailing `{"type": "session-repro", "repro": {...}}` record.
- Backs up untouched originals before first rewrite and writes atomically while preserving mtime.
"""

from __future__ import annotations

import copy
import filecmp
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..fs.handlers import SNIFF, SessionHandler
from .registry import (
    REPRO_RECORD_TYPE,
    cwd_from_path,
    evidence_hash,
    first_line,
    normalize_harness,
    normalize_session_uid,
    read_agy_summaries,
    valid_session_time,
)

REPRO_VERSION = 2
DEFAULT_MODEL = "haiku"
DEFAULT_MIN_AGE_MINUTES = 15.0
REPRO_CACHE_VERSION = 1
REPRO_CACHE_PATH = (
    Path(r"C:\.cache\session-repro\repro_cache.sqlite")
    if os.name == "nt"
    else Path.home() / ".cache" / "session-repro" / "repro_cache.sqlite"
)
_AUTO_REPRO_CACHE = object()

MAX_LLM_CLEAN_CHARS = 4000
MAX_CHUNK_MESSAGES = 25
MAX_CHUNK_CHARS = 14000
SHORT_REPLY_CONTEXT_CHARS = 160
ASSISTANT_CONTEXT_SNIPPET = 240
MAX_KNOWN_FOLDERS_PROMPT = 250
_CLEAN_LEN_GUARD_MIN_CHARS = 200
_CLEAN_LEN_GUARD_MIN_RATIO = 0.60
_CLEAN_LEN_GUARD_MAX_RATIO = 1.40
_REPRO_MARKER_BYTES = b'"session-repro"'
_AGY_SUMMARY_CACHE: dict[str, tuple[int, dict[str, dict[str, Any]]]] = {}

CATEGORIES: tuple[str, ...] = ("spec", "correction", "question", "decision", "steering")
CATEGORY_SET = frozenset(CATEGORIES)
LLM_CATEGORIES: tuple[str, ...] = (*CATEGORIES, "junk")
LLM_CATEGORY_SET = frozenset(LLM_CATEGORIES)

CATEGORY_ALIASES: dict[str, str] = {
    "spec": "spec",
    "specification": "spec",
    "correction": "correction",
    "question": "question",
    "thinking": "question",
    "question/thinking": "question",
    "question_thinking": "question",
    "decision": "decision",
    "steering": "steering",
}

CATCHALL_FOLDERS = frozenset({"", "Dev", "Home", "Work", "Projects", "D:/", "D:/_", "C:/", "/"})

IGNORED_JSONL_NAMES = frozenset({
    "journal.jsonl",
    "history.jsonl",
    "events.jsonl",
    "telemetry.jsonl",
    "metrics.jsonl",
    "debug.jsonl",
    "audit.jsonl",
})

EXCLUDED_SCAN_DIRS = frozenset({
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "chunks",
    "subagents",
    "claude.not",
    "_repro",
    "backups",
})

_TEXT_BLOCK_TYPES = frozenset({"text", "input_text", "output_text"})
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)

_ELECTRON_SKIP_FLAGS = frozenset({
    "--type=gpu-process",
    "--type=renderer",
    "--type=utility",
    "--type=crashpad-handler",
    "--type=zygote",
})
_ACTIVE_ENV_VARS = ("CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "AGY_CONVERSATION_ID", "GEMINI_SESSION_ID")
_SESSION_CLI_FLAGS = frozenset({"--conversation", "--resume", "-r", "--session-id", "--thread-id"})
_SESSION_CLI_SUBCMDS = frozenset({"resume", "fork"})

_SESSION_CONTEXT_RE = re.compile(r"<session_context>.*?</session_context>\s*", re.S | re.I)
_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.S | re.I)
_OV_CONTEXT_RE = re.compile(r"<openviking-context>.*?</openviking-context>\s*", re.S | re.I)

# Removable harness command/output junk lines
_DROP_TAG_RE = re.compile(
    r"^\s*<(?:command-name|command-message|local-command-stdout|local-command-stderr|local-command-caveat)\b",
    re.I,
)
_BARE_SLASH_CMD_RE = re.compile(
    r"^\s*/(?:exit|quit|clear|compact|reset|help|status|cost|context|doctor|login|logout|mcp|model|effort|"
    r"permissions|resume|fork|review|init|memory|config|vim|voice|plugins|marketplace|upgrade|usage|bug|ide|"
    r"terminal-setup|fast|slow|think|output-style)\b(?:\s+\S{1,24})?\s*$",
    re.I,
)
_BARE_WORD_CMD_RE = re.compile(r"^\s*(?:exit|quit|login|upgrade|plugins|marketplace)\s*$", re.I)
_PUNCT_ONLY_RE = re.compile(r"^[\s/\\.,!?;:\-_~`*#|]+$")
_DROP_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*A command failed\.\s+Diagnose\b", re.I),
    re.compile(r"^\s*\[Request interrupted by user\b", re.I),
    re.compile(r"^\s*ultraplan(?:\s+terminated|:\s*session creation failed)\b", re.I),
    re.compile(
        r"^\s*(?:hook diagnostic only\.?\s*)?(?:reply|respond|output|answer)"
        r"(?:\s+with)?(?:\s+the)?(?:\s+single)?(?:\s+word)?(?:\s+exactly)?\s*:?\s*"
        r"(?:ok|[A-Z][A-Z0-9_]{1,})(?:\s+only)?[.!;,]*"
        r"(?:\s*(?:do not (?:use|call) tools|without using tools)[.!]?)?\s*$",
        re.I,
    ),
    re.compile(r"^\s*Your last reply to Alex is quoted below\.", re.I),
    re.compile(r"^\s*This is a read-only connectivity check\.", re.I),
    re.compile(r"^\s*\*{0,2}you are a memory relevance compressor utility\b", re.I),
)

# Non-human harness context/compaction lines to preserve untouched (not Alex's messages, not deleted)
_PASSTHROUGH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*This session is being continued from a previous conversation\b", re.I),
    re.compile(r"^\s*#\s*AGENTS\.md instructions\b", re.I),
    re.compile(r"^\s*Base directory for this skill:", re.I),
    re.compile(r"^\s*Another Claude session sent a message:", re.I),
    re.compile(r"^\s*The previous response failed to produce a valid tool call\.", re.I),
    re.compile(r"^\s*Continuing from \[[^\]]*\]\(chatgpt-conversation://", re.I),
    re.compile(r"^\s*[Uu]ser['’]s request:"),
    re.compile(r"^\s*Apply the current project instructions to this scenario:", re.I),
    re.compile(
        r"^\s*<(?:environment_context|recommended_plugins|turn_aborted|scheduled-task|"
        r"task-notification|subagent_notification|codex_delegation|codex_internal_context|"
        r"user_shell_command|bash-input|bash-stdout|bash-stderr|"
        r"cross-session-message|artifact-content-authored-by-others|send_user_message_question_reply)\b",
        re.I,
    ),
)

# Unmistakable bare steering continuations (leave yes/no/approved/stop to LLM so decision vs correction vs steering stays accurate)
_BARE_STEERING_RE = re.compile(
    r"^\s*(?:ok|okay|k|go|go ahead|continue|proceed|keep going|do it|done|"
    r"thanks|thank you|thx|ty|looks good|lgtm|ship it|great|good|perfect|sounds good)[.!?\s]*$",
    re.I,
)

_SCRATCHPAD_RE = re.compile(r"[\\/]tmp[\\/]claude[\\/].*[\\/]scratchpad", re.I)
_WIN_SLUG_RE = re.compile(r"^([A-Za-z])--(.*)$")
_POSIX_HOME_RE = re.compile(r"^-(?:home|Users)-([^-/]+)(?:-(.*))?$", re.I)
_PATH_MENTION_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]Dev[/\\]|~[/\\]|/home/alex/|/Users/alex/|/mnt/d/Dev/)"
    r"([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+|\\\\[A-Za-z0-9._-]+|\\[A-Za-z0-9._-]+){0,2})",
    re.I,
)
_KNOWN_ROOT_ALIAS = {
    "ran/iot": "IoT",
    "ran/appdaemon/adev/y2": "y2",
    "ran/appdaemon": "IoT",
    "home/agents/md": "AGENTS.md",
    "home/agents.md": "AGENTS.md",
}

_TOOL_PATH_KEYS = frozenset({
    "file_path",
    "path",
    "Path",
    "target_file",
    "AbsolutePath",
    "TargetFile",
    "DirectoryPath",
    "SearchPath",
    "workdir",
    "cwd",
    "command",
    "CommandLine",
})

_AUTO_DEV_ROOT = object()

REPRO_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["messages", "folder"],
    "properties": {
        "messages": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["idx", "category", "clean_text"],
                "properties": {
                    "idx": {"type": "integer"},
                    "category": {"type": "string", "enum": list(LLM_CATEGORIES)},
                    "clean_text": {"type": "string"},
                },
            },
        },
        "folder": {
            "type": "object",
            "required": ["resolved_folder", "status", "reason", "confidence"],
            "properties": {
                "resolved_folder": {"type": "string"},
                "status": {"type": "string", "enum": ["ok", "relocated"]},
                "reason": {"type": "string"},
                "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            },
        },
    },
}

REPRO_INSTRUCTIONS = """You are reprocessing one of Alex's AI coding session `.jsonl` transcripts.

Task 1 — For each numbered user message, return {idx, category, clean_text}:
- clean_text: fix typos, spelling, voice-dictation mishearings (e.g. "reporo"/"repor" -> "repro", "bakfill" -> "backfill", "Make\\s sense?" -> "Makes sense?", "I scratched that" -> "scratch that"), duplicate stutter words ("to to", "did, did", "I I"), verbal fillers ("uh", "um"), and basic punctuation while preserving Alex's exact meaning, vocabulary, technical names (d26, gppu, RAN, CRAP, IoT, y2, OpenViking, Dagster26, tui.ps1, S2, S8, jsonl, etc.), and terse style. Never expand, rephrase into formal prose, or invent details he did not say. For junk messages, return "".
- category (choose the single best fit):
  - "spec": product requirement, feature specification, architecture/UI/behavior rule, workflow rule, or constraint describing what the product/system should do.
  - "correction": correcting a mistake, wrong assumption, wrong fact, wrong requirement, or misinterpretation ("No, ...", "that's wrong, it should be ...", "you missed X").
  - "question": question or thinking out loud — asking for facts, status, or explanation, brainstorming, or weighing trade-offs before deciding ("what is local?", "Good coverage?", "what if we do X vs Y?").
  - "decision": choosing an option, resolving an open question, approving/locking in a direction ("use LinkML", "go with option 2", "put these under gppu.sessions", "don't build X").
  - "steering": catch-all for directing or wrestling the model — operational commands ("run tests", "commit and push", "check logs"), pacing/continuations ("continue", "stop", "keep going", "focus on X first", "yes, go ahead"), or process-level prompts that do not define a product spec or durable decision.
  - "junk": harness command, system wrapper, or automated probe not typed by Alex (will be removed from the transcript).
- When a single message combines a substantive spec/decision/correction with a trailing check-in like "Make sense?" or "Good coverage?" or steering like "do that now", choose the substantive category (`spec` > `decision` > `correction` > `question` > `steering`).

Task 2 — Consolidate the session's working folder:
- You are given raw_cwd, canonical_folder (Mac/PC/WSL normalized), whether it is a catch-all folder, path signals found in messages and tool calls, and the list of known canonical folders.
- If canonical_folder is accurate for what the session worked on, return resolved_folder=canonical_folder, status="ok".
- If the session started in a catch-all folder (Dev, Home, Work, Projects, D:/, empty) OR clearly worked on a DIFFERENT repository/project than canonical_folder, return the best matching folder chosen VERBATIM from known_folders with status="relocated", a one-sentence reason citing concrete evidence, and confidence ("high", "medium", or "low").
- Never invent a folder name or use a code/domain word that is not in known_folders; if no known_folder fits clearly, keep canonical_folder with status="ok" and confidence="low".
"""


def normalize_category(raw: str) -> str:
    """Normalize a category name or alias (e.g. `question/thinking` -> `question`); raises on unknown values."""
    key = str(raw or "").strip().casefold()
    if key in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[key]
    raise ValueError(f"unknown category {raw!r}; expected one of {', '.join(CATEGORIES)}")


def _extract_text_from_content(content: Any) -> str:
    """Extract concatenated text from a message content string or content-block list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str) and block:
                parts.append(block)
            elif isinstance(block, Mapping):
                btype = block.get("type")
                if not btype or btype in _TEXT_BLOCK_TYPES:
                    txt = block.get("text")
                    if isinstance(txt, str) and txt:
                        parts.append(txt)
        return "\n".join(parts)
    return str(content or "")


def _content_has_tool_result(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    return any(isinstance(b, Mapping) and b.get("type") == "tool_result" for b in content)


def _content_has_non_text_blocks(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for block in content:
        if isinstance(block, Mapping):
            btype = block.get("type")
            if btype and btype not in _TEXT_BLOCK_TYPES:
                return True
    return False


def _replace_text_in_content(content: Any, clean_text: str, *, default_block_type: str = "text") -> Any:
    """Replace text inside a string or content-block list while preserving non-text blocks (e.g. images)."""
    if isinstance(content, str):
        return clean_text
    if isinstance(content, list):
        out: list[Any] = []
        inserted = False
        first_text_type = default_block_type
        for block in content:
            if isinstance(block, Mapping) and (not block.get("type") or block.get("type") in _TEXT_BLOCK_TYPES):
                if not inserted:
                    btype = block.get("type") or first_text_type
                    new_block = dict(block)
                    new_block["type"] = btype
                    new_block["text"] = clean_text
                    out.append(new_block)
                    inserted = True
            elif isinstance(block, str):
                if not inserted:
                    out.append(clean_text)
                    inserted = True
            else:
                out.append(copy.deepcopy(block))
        if not inserted:
            out.insert(0, {"type": default_block_type, "text": clean_text})
        return out
    return clean_text


def extract_user_text(data: Any, *, harness: str | None = None) -> str:
    """Extract raw user text from a transcript record across all supported harnesses."""
    if not isinstance(data, Mapping):
        return str(data or "")

    att = data.get("attachment")
    if isinstance(att, Mapping) and att.get("type") == "queued_command":
        content = att.get("prompt")
    elif isinstance(msg := data.get("message"), Mapping) and "content" in msg:
        content = msg.get("content")
    elif isinstance(payload := data.get("payload"), Mapping) and ("content" in payload or "message" in payload):
        content = payload.get("content") if "content" in payload else payload.get("message")
    elif "content" in data:
        content = data.get("content")
    elif "text" in data:
        content = data.get("text")
    else:
        content = ""
    return _extract_text_from_content(content)


def strip_harness_envelopes(raw_text: str) -> str:
    """Strip harness wrappers (`<USER_REQUEST>`, `<ide_opened_file>`, `<session_context>`, `<openviking-context>`, etc.)."""
    text = str(raw_text or "")
    text = _SESSION_CONTEXT_RE.sub("", text)
    text = _SYSTEM_REMINDER_RE.sub("", text)
    text = _OV_CONTEXT_RE.sub("", text)
    typed = SessionHandler.typed(text)
    return typed.strip()


def classify_message_deterministic(
    raw_text: str,
    *,
    raw_data: Mapping[str, Any] | None = None,
    harness: str | None = None,
    cwd: str | None = None,
    has_non_text_blocks: bool = False,
) -> dict[str, Any]:
    """Fast zero-LLM pass: distinguishes removable junk, non-human passthrough, bare steering, and LLM candidates.

    Returns:
      {
        "action": "drop" | "passthrough" | "keep",
        "resolved": bool,           # True if deterministic pass is final
        "category": str | None,     # "junk" | "steering" | None
        "text": str,                # envelope-stripped text ("" for drop/passthrough)
        "reason": str,
      }
    """
    raw_str = str(raw_text or "").strip()

    if isinstance(raw_data, Mapping):
        if raw_data.get("isSidechain") is True:
            return {"action": "passthrough", "resolved": True, "category": None, "text": "", "reason": "sidechain_message"}
        if harness == "cc" and cwd and _SCRATCHPAD_RE.search(cwd):
            att = raw_data.get("attachment")
            queued = isinstance(att, Mapping) and att.get("type") == "queued_command"
            origin = (att if queued else raw_data).get("origin") or {}
            turn = origin.get("kind") if isinstance(origin, Mapping) else None
            turn = turn or raw_data.get("turnOrigin")
            if turn == "sdk" and not has_non_text_blocks:
                return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "scratchpad_sdk"}
        if raw_data.get("isMeta") is True:
            if _DROP_TAG_RE.match(raw_str) and not has_non_text_blocks:
                return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "meta_command_junk"}
            return {"action": "passthrough", "resolved": True, "category": None, "text": "", "reason": "meta_passthrough"}

    if not raw_str:
        if has_non_text_blocks:
            return {"action": "passthrough", "resolved": True, "category": None, "text": "", "reason": "non_text_only"}
        return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "empty"}

    if _DROP_TAG_RE.match(raw_str) and not has_non_text_blocks:
        return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "harness_command_tag"}

    for pat in _PASSTHROUGH_PATTERNS:
        if pat.match(raw_str):
            return {"action": "passthrough", "resolved": True, "category": None, "text": "", "reason": "harness_context"}

    for pat in _DROP_TEXT_PATTERNS:
        if pat.match(raw_str) and not has_non_text_blocks:
            return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "harness_junk"}

    if (_BARE_SLASH_CMD_RE.match(raw_str) or _BARE_WORD_CMD_RE.match(raw_str)) and not has_non_text_blocks:
        return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "slash_command"}

    cleaned = strip_harness_envelopes(raw_str)
    if not cleaned:
        if has_non_text_blocks:
            return {"action": "passthrough", "resolved": True, "category": None, "text": "", "reason": "envelope_with_non_text"}
        # Pure envelope/reminder wrapper with no human prompt: keep untouched unless unmistakably a slash/command/probe
        stripped_wrappers = _OV_CONTEXT_RE.sub("", _SYSTEM_REMINDER_RE.sub("", _SESSION_CONTEXT_RE.sub("", raw_str))).strip()
        if not stripped_wrappers:
            return {"action": "passthrough", "resolved": True, "category": None, "text": "", "reason": "wrapper_only"}
        if _BARE_SLASH_CMD_RE.match(stripped_wrappers) or _BARE_WORD_CMD_RE.match(stripped_wrappers) or _PUNCT_ONLY_RE.match(stripped_wrappers):
            return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "slash_command"}
        if any(pat.match(stripped_wrappers) for pat in _DROP_TEXT_PATTERNS):
            return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "harness_junk"}
        return {"action": "passthrough", "resolved": True, "category": None, "text": "", "reason": "non_human_envelope"}

    if (_BARE_SLASH_CMD_RE.match(cleaned) or _BARE_WORD_CMD_RE.match(cleaned) or _PUNCT_ONLY_RE.match(cleaned)) and not has_non_text_blocks:
        return {"action": "drop", "resolved": True, "category": "junk", "text": "", "reason": "slash_command"}

    if _BARE_STEERING_RE.match(cleaned):
        return {"action": "keep", "resolved": True, "category": "steering", "text": cleaned, "reason": "bare_steering"}

    return {"action": "keep", "resolved": False, "category": None, "text": cleaned, "reason": ""}


def _resolve_dev_root(dev_root: Any) -> Path | None:
    if dev_root is not _AUTO_DEV_ROOT:
        return Path(dev_root) if dev_root is not None else None
    if os.name == "nt" and Path(r"D:\Dev").is_dir():
        return Path(r"D:\Dev")
    return None


def discover_known_folders(dev_root: Path | None | object = _AUTO_DEV_ROOT) -> tuple[str, ...]:
    """Build the canonical repo/project folder catalog from `dev_root` (when present) plus well-known roots."""
    resolved_dev = _resolve_dev_root(dev_root)
    found: list[str] = []
    seen: set[str] = set()

    def _add(item: str) -> None:
        key = item.casefold()
        if item and key not in seen:
            seen.add(key)
            found.append(item)

    if resolved_dev is not None and resolved_dev.is_dir():
        for repo in sorted(resolved_dev.iterdir(), key=lambda p: p.name.casefold()):
            if not repo.is_dir() or repo.name.startswith(".") or repo.name.endswith(".none"):
                continue
            _add(repo.name)
            if repo.name in ("RAN", "CRAP", "IoT"):
                for sub in sorted(repo.iterdir(), key=lambda p: p.name.casefold()):
                    if not sub.is_dir() or sub.name.startswith((".", "_", "archive")):
                        continue
                    _add(f"{repo.name}/{sub.name}")
                    if repo.name == "CRAP" and sub.name == "Projects":
                        for proj in sorted(sub.iterdir(), key=lambda p: p.name.casefold()):
                            if proj.is_dir() and not proj.name.startswith("."):
                                _add(f"CRAP/Projects/{proj.name}")
                    elif repo.name == "RAN" and sub.name in ("Services", "Systems"):
                        for svc in sorted(sub.iterdir(), key=lambda p: p.name.casefold()):
                            if svc.is_dir() and not svc.name.startswith("."):
                                _add(f"RAN/{sub.name}/{svc.name}")

    for base in (
        "RAN",
        "RAN/AI",
        "RAN/Hosts",
        "RAN/Services/OpenViking",
        "RAN/Skills",
        "RAN/Systems/ld",
        "CRAP",
        "CRAP/Projects/Dagster26",
        "CRAP/Projects/FileIndexer",
        "IoT",
        "gppu",
        "y2",
        "A",
        "dotfiles",
        "SD.agents",
        "Work",
        "Projects",
    ):
        _add(base)
    return tuple(found)


def _decode_slug_segments(remainder: str, base_dir: Path | None) -> list[str]:
    """Decode hyphen-joined Claude path slug segments using real directory names when `base_dir` exists."""
    if not remainder:
        return []
    tokens = remainder.split("-")
    out: list[str] = []
    cur = base_dir if (base_dir is not None and base_dir.is_dir()) else None
    i = 0
    while i < len(tokens):
        leading_special = False
        if tokens[i] == "":
            leading_special = True
            while i < len(tokens) and tokens[i] == "":
                i += 1
            if i >= len(tokens):
                break
        matched_name: str | None = None
        matched_end = i + 1
        if cur is not None and cur.is_dir():
            try:
                entries = {e.name.casefold(): e.name for e in cur.iterdir() if e.is_dir()}
            except OSError:
                entries = {}
            for end in range(len(tokens), i, -1):
                joined_dash = "-".join(tokens[i:end])
                joined_underscore = "_".join(tokens[i:end])
                joined_dot = ".".join(tokens[i:end])
                joined_space = " ".join(tokens[i:end])
                base_cands = (joined_dash, joined_underscore, joined_dot, joined_space)
                cands = (
                    tuple(f".{c}" for c in base_cands)
                    + tuple(f"_{c}" for c in base_cands)
                    + base_cands
                    if leading_special
                    else base_cands
                )
                for cand in cands:
                    if cand.casefold() in entries:
                        matched_name = entries[cand.casefold()]
                        matched_end = end
                        break
                if matched_name is not None:
                    break
        if matched_name is not None:
            out.append(matched_name)
            cur = cur / matched_name if cur is not None else None
            i = matched_end
        else:
            out.append(tokens[i])
            cur = None
            i += 1
    return out


def encode_claude_slug(local_path: str | Path) -> str:
    """Encode a local filesystem path into Claude Code's project folder slug (`D:\\Dev\\RAN` -> `D--Dev-RAN`)."""
    raw = str(local_path).rstrip("/\\")
    if len(raw) == 2 and raw[1] == ":":
        raw += "\\"
    return re.sub(r"[^A-Za-z0-9-]", "-", raw)


def decode_claude_slug(raw_cwd: str, *, dev_root: Path | None = None) -> tuple[str, str]:
    """Decode a Claude Code encoded project slug (`D--Dev-RAN`, `-home-alex-RAN`) into a normalized path.

    Returns `(decoded_path, platform_hint)` where `platform_hint` is `"W11" | "WSL/Linux" | "MacOS" | "raw"`.
    """
    text = str(raw_cwd or "").strip()
    if not text:
        return "", "raw"

    if "/" in text or "\\" in text or ":" in text:
        norm = text.replace("\\", "/").rstrip("/")
        if len(norm) >= 2 and norm[1] == ":":
            norm = norm[0].upper() + norm[1:]
            return (norm + "/") if len(norm) == 2 else norm, "W11"
        if norm.lower().startswith("/mnt/") and len(norm) >= 6:
            return norm, "WSL/Linux"
        if norm.startswith("/Users/"):
            return norm, "MacOS"
        if norm.startswith("/home/"):
            return norm, "WSL/Linux"
        return norm or "/", "raw"

    if m := _WIN_SLUG_RE.match(text):
        drive = m.group(1).upper()
        rest = m.group(2)
        if not rest:
            return f"{drive}:/", "W11"
        if rest == "-":
            return f"{drive}:/_", "W11"
        drive_root = Path(f"{drive}:/")
        base = drive_root if (dev_root is not None and drive_root.is_dir()) else None
        if rest.lower().startswith("dev-") and dev_root is not None and dev_root.is_dir():
            segs = ["Dev", *_decode_slug_segments(rest[4:], dev_root)]
        elif rest.lower() == "dev":
            segs = ["Dev"]
        elif rest.startswith("-"):
            segs = [rest.strip("-") or "_"]
        else:
            segs = _decode_slug_segments(rest, base)
        return f"{drive}:/" + "/".join(segs), "W11"

    if m := _POSIX_HOME_RE.match(text):
        prefix = "Users" if text.startswith("-Users-") else "home"
        user = m.group(1)
        rest = (m.group(2) or "").strip("-")
        plat = "MacOS" if prefix == "Users" else "WSL/Linux"
        if not rest:
            return f"/{prefix}/{user}", plat
        segs = _decode_slug_segments(rest, dev_root if user.lower() == "alex" else None)
        return f"/{prefix}/{user}/" + "/".join(segs), plat

    return text, "raw"


def canonicalize_folder(
    raw_cwd: str | None,
    *,
    dev_root: Path | None | object = _AUTO_DEV_ROOT,
    known_repos: Collection[str] = (),
) -> dict[str, Any]:
    """Consolidate a raw Mac / PC / WSL / Linux / Claude-slug working folder into one canonical logical folder."""
    raw = str(raw_cwd or "").strip()
    if not raw:
        return {
            "raw_cwd": "",
            "decoded_path": "",
            "canonical_folder": "",
            "platform_source": "unknown",
            "is_catchall": True,
            "normalized": False,
        }

    resolved_dev = _resolve_dev_root(dev_root)
    repo_map: dict[str, str] = {}
    if resolved_dev is not None and resolved_dev.is_dir():
        for p in resolved_dev.iterdir():
            if p.is_dir() and not p.name.startswith("."):
                repo_map[p.name.casefold()] = p.name
    for r in known_repos:
        top = r.split("/")[0]
        if top and top.casefold() not in repo_map:
            repo_map[top.casefold()] = top
    for builtin in ("RAN", "CRAP", "IoT", "gppu", "y2", "A", "dotfiles", "AGENTS.md", "SD.agents", "OpenViking"):
        if builtin.casefold() not in repo_map:
            repo_map[builtin.casefold()] = builtin

    decoded, plat = decode_claude_slug(raw, dev_root=resolved_dev)
    norm = decoded.replace("\\", "/").rstrip("/")
    low = norm.casefold()

    canonical = ""
    if low.startswith("/mnt/") and len(norm) >= 6 and (len(norm) == 6 or norm[6] == "/"):
        drive = norm[5].upper()
        tail = norm[7:] if len(norm) > 6 else ""
        norm = f"{drive}:/{tail}".rstrip("/")
        low = norm.casefold()

    sd_prefixes = ("d:/sd.agents", "/mnt/s1/sd.agents", "/users/alex/sd.agents", "/home/alex/sd.agents")
    for pfx in sd_prefixes:
        if low == pfx or low.startswith(pfx + "/"):
            tail = norm[len(pfx) :].lstrip("/")
            canonical = f"SD.agents/{tail}" if tail else "SD.agents"
            break

    if not canonical:
        if low == "d:/dev":
            canonical = "Dev"
        elif low.startswith("d:/dev/"):
            tail = norm[len("D:/Dev/") :].strip("/")
            parts = tail.split("/")
            if parts and parts[0].casefold() in repo_map:
                parts[0] = repo_map[parts[0].casefold()]
            canonical = "/".join(parts)

    if not canonical:
        for root_name in ("Work", "Projects"):
            pfx = f"d:/{root_name.lower()}"
            if low == pfx:
                canonical = root_name
                break
            if low.startswith(pfx + "/"):
                tail = norm[len(pfx) :].lstrip("/")
                canonical = f"{root_name}/{tail}"
                break

    if not canonical:
        home_prefixes = ("c:/users/alex", "/home/alex", "/users/alex", "~")
        for pfx in home_prefixes:
            if low == pfx or low == pfx + "/_":
                canonical = "Home"
                break
            if low.startswith(pfx + "/"):
                tail = norm[len(pfx) :].lstrip("/")
                parts = tail.split("/")
                first = parts[0].casefold()
                if first in repo_map:
                    parts[0] = repo_map[first]
                    canonical = "/".join(parts)
                elif first == "dev":
                    rest = parts[1:]
                    if not rest:
                        canonical = "Dev"
                    else:
                        if rest[0].casefold() in repo_map:
                            rest[0] = repo_map[rest[0].casefold()]
                        canonical = "/".join(rest)
                elif first == "work":
                    canonical = "/".join(["Work", *parts[1:]])
                elif first == "projects":
                    canonical = "/".join(["Projects", *parts[1:]])
                else:
                    canonical = f"Home/{tail}"
                break

    if not canonical:
        if low in ("d:", "d:/"):
            canonical = "D:/"
        elif low in ("d:/_", "d:/--"):
            canonical = "D:/_"
        elif low in ("c:", "c:/"):
            canonical = "C:/"
        else:
            canonical = norm or "/"

    can_low = canonical.casefold()
    for old_pfx, new_pfx in _KNOWN_ROOT_ALIAS.items():
        if can_low == old_pfx:
            canonical = new_pfx
            break
        if can_low.startswith(old_pfx + "/"):
            canonical = new_pfx + canonical[len(old_pfx) :]
            break

    is_catchall = canonical in CATCHALL_FOLDERS or (
        canonical.startswith(("Work/", "Projects/")) and len(canonical.split("/")) <= 2
    )
    return {
        "raw_cwd": raw,
        "decoded_path": decoded,
        "canonical_folder": canonical,
        "platform_source": plat,
        "is_catchall": is_catchall,
        "normalized": canonical.casefold() != raw.replace("\\", "/").rstrip("/").casefold(),
    }


def extract_folder_signals(
    texts: Sequence[str],
    known_repos: Collection[str],
) -> list[tuple[str, int]]:
    """Count explicit repository/folder mentions inside text snippets as deterministic relocation evidence."""
    repo_lookup = {r.split("/")[0].casefold(): r.split("/")[0] for r in known_repos if r}
    known_deep = {r.casefold(): r for r in known_repos if "/" in r}
    counts: Counter[str] = Counter()
    for text in texts:
        if not text:
            continue
        for match in _PATH_MENTION_RE.finditer(text):
            frag = match.group(1).replace("\\", "/").strip("/")
            parts = [p for p in frag.split("/") if p]
            if not parts:
                continue
            top = parts[0].casefold()
            if top in repo_lookup:
                canon_parts = [repo_lookup[top], *parts[1:]]
                # Prefer the deepest matching known folder (e.g. CRAP/Projects/Dagster26, RAN/Services/OpenViking)
                chosen = repo_lookup[top]
                for depth in (3, 2):
                    if len(canon_parts) >= depth:
                        cand = "/".join(canon_parts[:depth])
                        if cand.casefold() in known_deep:
                            chosen = known_deep[cand.casefold()]
                            break
                else:
                    if len(canon_parts) >= 2:
                        chosen = "/".join(canon_parts[:2])
                counts[chosen] += 1
        for key_token, target in (
            ("dagster26", "CRAP/Projects/Dagster26"),
            ("fileindexer", "CRAP/Projects/FileIndexer"),
            ("file_indexer", "CRAP/Projects/file_indexer"),
            ("openviking", "RAN/Services/OpenViking"),
            ("gppu", "gppu"),
            ("mqtt2", "IoT"),
        ):
            if re.search(rf"\b{re.escape(key_token)}\b", text, re.I):
                counts[target] += 1
    return counts.most_common(6)


def _iter_tool_call_strings(record: Mapping[str, Any]) -> list[str]:
    """Extract file-path/command argument strings from tool calls inside one transcript record."""
    out: list[str] = []

    def _collect(obj: Any) -> None:
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                if k in _TOOL_PATH_KEYS and isinstance(v, str) and v.strip():
                    out.append(v)
                elif isinstance(v, (Mapping, list)):
                    _collect(v)
        elif isinstance(obj, list):
            for item in obj:
                _collect(item)

    # Claude Code assistant tool_use blocks
    if record.get("type") == "assistant" and isinstance(msg := record.get("message"), Mapping):
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, Mapping) and block.get("type") == "tool_use":
                    _collect(block.get("input"))
    # Codex function_call / custom_tool_call
    elif record.get("type") == "response_item" and isinstance(pl := record.get("payload"), Mapping):
        ptype = str(pl.get("type") or "")
        if ptype in ("function_call", "custom_tool_call"):
            args = pl.get("arguments") or pl.get("input")
            if isinstance(args, str) and args.strip():
                try:
                    _collect(json.loads(args))
                except json.JSONDecodeError:
                    out.append(args)
            elif isinstance(args, Mapping):
                _collect(args)
    # Antigravity PLANNER_RESPONSE tool_calls
    elif record.get("type") == "PLANNER_RESPONSE" and isinstance(tcs := record.get("tool_calls"), list):
        for tc in tcs:
            _collect(tc)
    return out


def extract_jsonl_path_signals(
    records: Sequence[Mapping[str, Any]],
    user_texts: Sequence[str],
    known_repos: Collection[str],
) -> list[tuple[str, int]]:
    """Combine repo/folder signals from both Alex's user text and tool-call paths in the JSONL."""
    snippets = list(user_texts)
    for rec in records:
        snippets.extend(_iter_tool_call_strings(rec))
    return extract_folder_signals(snippets, known_repos)


def reprocess_session_llm(
    session_ctx: Mapping[str, Any],
    numbered_messages: Sequence[tuple[int, str]],
    known_folders: Sequence[str],
    *,
    model: str = DEFAULT_MODEL,
    timeout: int = 90,
) -> dict[str, Any]:
    """Run one structured `claude -p` pass for dictation cleanup, 5-way categorization, and folder consolidation."""
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise RuntimeError("`claude` CLI not found on PATH; required for LLM session reprocessing")

    lines = [
        f"Session: [{session_ctx.get('harness', '?')}] {session_ctx.get('uid', '')}",
        f"Title: {session_ctx.get('title') or '(none)'}",
        f"raw_cwd: {session_ctx.get('raw_cwd') or '(none)'}",
        f"canonical_folder: {session_ctx.get('canonical_folder') or '(none)'}",
        f"is_catchall_folder: {bool(session_ctx.get('is_catchall'))}",
    ]
    if session_ctx.get("path_signals"):
        sig_str = ", ".join(f"{folder} ({cnt}x)" for folder, cnt in session_ctx["path_signals"])
        lines.append(f"path_signals: {sig_str}")
    ordered_folders: list[str] = []
    seen_cf: set[str] = set()
    for sig_folder, _ in session_ctx.get("path_signals") or ():
        cf = sig_folder.casefold()
        if cf not in seen_cf:
            seen_cf.add(cf)
            ordered_folders.append(sig_folder)
    for kf in known_folders:
        cf = kf.casefold()
        if cf not in seen_cf:
            seen_cf.add(cf)
            ordered_folders.append(kf)
    lines.append("known_folders: " + ", ".join(ordered_folders[:MAX_KNOWN_FOLDERS_PROMPT]))
    lines.append("")
    lines.append("Alex's user messages (in chronological order):")
    reply_context = session_ctx.get("reply_context") or {}
    for idx, msg_text in numbered_messages:
        if len(msg_text) > MAX_LLM_CLEAN_CHARS:
            preview = (
                msg_text[:2000]
                + "\n...[truncated for classification only; do not rewrite]...\n"
                + msg_text[-400:]
            )
            lines.append(f'[{idx}] (CLASSIFY ONLY — return clean_text="") {preview}')
        elif idx in reply_context and len(msg_text) <= SHORT_REPLY_CONTEXT_CHARS:
            lines.append(f"[{idx}] (replying to assistant: {reply_context[idx]!r}) {msg_text}")
        else:
            lines.append(f"[{idx}] {msg_text}")

    prompt = REPRO_INSTRUCTIONS + "\n\n" + "\n".join(lines)
    cmd = [
        claude_bin,
        "-p",
        "--no-session-persistence",
        "--model",
        model,
        "--output-format",
        "json",
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--settings",
        '{"disableAllHooks": true}',
        "--disable-slash-commands",
        "--system-prompt",
        "Return strict JSON matching the provided schema.",
        "--json-schema",
        json.dumps(REPRO_SCHEMA),
    ]
    proc = subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:500]
        raise RuntimeError(f"claude -p failed ({proc.returncode}): {detail}")
    payload = json.loads(proc.stdout)
    if payload.get("is_error") or "structured_output" not in payload:
        raise RuntimeError(f"claude -p error: {payload.get('subtype')} {str(payload.get('result'))[:400]}")
    return payload["structured_output"]


def _parse_since_cutoff(since: str | None) -> datetime | None:
    if not since or since.strip().lower() == "all":
        return None
    s = since.strip().lower()
    if m := re.fullmatch(r"(\d+)\s*([dhm])", s):
        n, unit = int(m.group(1)), m.group(2)
        delta = timedelta(days=n) if unit == "d" else (timedelta(hours=n) if unit == "h" else timedelta(minutes=n))
        return datetime.now(UTC) - delta
    dt = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _record_timestamp(record: Mapping[str, Any]) -> datetime | None:
    for scope in (record, record.get("payload"), record.get("message")):
        if not isinstance(scope, Mapping):
            continue
        for key in ("timestamp", "ts", "created_at", "time"):
            val = scope.get(key)
            if val is not None:
                dt = valid_session_time(val)
                if dt is not None:
                    return dt
    return None


def _agy_summary_for_path(path: Path | None) -> dict[str, Any] | None:
    """Look up Antigravity conversation summary metadata from `conversation_summaries.db` (cached by db mtime)."""
    if path is None:
        return None
    for parent in path.parents:
        if parent.parent.name == "brain" and _UUID_RE.fullmatch(parent.name):
            root = parent.parent.parent
            sdb = root / "conversation_summaries.db"
            if not sdb.is_file():
                return None
            try:
                mtime_ns = sdb.stat().st_mtime_ns
            except OSError:
                return None
            key = _real_norm(root)
            cached = _AGY_SUMMARY_CACHE.get(key)
            if cached is None or cached[0] != mtime_ns:
                summaries = read_agy_summaries(root)
                _AGY_SUMMARY_CACHE[key] = (mtime_ns, summaries)
            else:
                summaries = cached[1]
            return summaries.get(parent.name.lower())
    return None


def _is_agy_subagent(records: Sequence[Mapping[str, Any]], path: Path | None) -> bool:
    """Detect Antigravity subagent transcripts via `conversation_summaries.db` or explicit subagent framing."""
    summary = _agy_summary_for_path(path)
    if summary and (summary.get("parent_id") or int(summary.get("nesting_depth") or 0) > 0):
        return True
    has_user = any(rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT" for rec in records)
    if not has_user:
        for rec in records[:SNIFF]:
            if rec.get("type") == "SYSTEM_MESSAGE":
                txt = _extract_text_from_content(rec.get("content"))
                if "<subagent_reminder>" in txt:
                    return True
    return False


def _is_paginated_codex_stream(records: Sequence[Mapping[str, Any]], harness: str | None) -> bool:
    """Detect paginated Codex JSONL streams even after resume/repro ordinal shifts."""
    if harness != "cx" or not records:
        return False
    first = records[0]
    payload = first.get("payload")
    return (
        first.get("type") == "session_meta"
        and isinstance(payload, Mapping)
        and payload.get("history_mode") == "paginated"
        and any(isinstance(r.get("ordinal"), int) for r in records)
    )


def _trim_assistant_snippet(text: str) -> str:
    compact = " ".join(str(text or "").split())
    if not compact:
        return ""
    if len(compact) <= ASSISTANT_CONTEXT_SNIPPET:
        return compact
    return "…" + compact[-(ASSISTANT_CONTEXT_SNIPPET - 1) :]


def _session_metadata_from_records(
    records: Sequence[Mapping[str, Any]],
    harness: str,
    path: Path | None,
) -> dict[str, Any]:
    """Extract `(uid, cwd, title)` directly from already-loaded JSONL records (plus Antigravity summary DB)."""
    line_tuple = tuple(records)
    raw_uid: str | None = None
    title: str | None = None
    cwd: str | None = None

    if harness == "cc":
        raw_uid = SessionHandler._claude_code_uid(line_tuple, path or Path("session.jsonl"))
        for rec in records:
            kind = rec.get("type")
            if kind == "custom-title" and rec.get("customTitle"):
                title = str(rec["customTitle"])
            elif kind == "ai-title" and rec.get("aiTitle") and not title:
                title = str(rec["aiTitle"])
            elif kind == "agent-name" and rec.get("agentName") and not title:
                title = str(rec["agentName"])
            if not cwd and isinstance(rec.get("cwd"), str) and rec["cwd"].strip():
                cwd = rec["cwd"].strip()
    elif harness == "cx":
        raw_uid = SessionHandler._codex_uid(line_tuple, path or Path("session.jsonl"))
        for rec in records:
            if rec.get("type") == "session_meta" and isinstance(pl := rec.get("payload"), Mapping):
                if isinstance(pl.get("cwd"), str) and pl["cwd"].strip():
                    cwd = pl["cwd"].strip()
                break
    elif harness in SessionHandler.UID:
        raw_uid = getattr(SessionHandler, SessionHandler.UID[harness])(line_tuple, path or Path("session.jsonl"))
        for rec in records:
            if isinstance(rec.get("cwd"), str) and rec["cwd"].strip():
                cwd = rec["cwd"].strip()
                break
        if harness == "agy":
            summary = _agy_summary_for_path(path)
            if summary:
                if not cwd and summary.get("cwd"):
                    cwd = str(summary["cwd"]).strip()
                if not title and summary.get("title"):
                    title = str(summary["title"]).strip()

    if not raw_uid and path is not None:
        uuids = _UUID_RE.findall(path.stem)
        if uuids:
            raw_uid = uuids[-1]
    if not cwd and path is not None:
        cwd = cwd_from_path(str(path))

    norm_uid, _, _, _ = normalize_session_uid(raw_uid)
    return {
        "uid": norm_uid or (path.stem if path is not None else ""),
        "cwd": cwd or "",
        "title": title or "",
    }


def _collect_user_slots(
    records: Sequence[dict[str, Any]],
    harness: str,
) -> list[dict[str, Any]]:
    """Locate logical user-message slots across the JSONL records for any supported harness.

    Each slot describes:
      - `primary_idx`: record index that gets tagged with `"repro"` (or sub-index for Gemini)
      - `mirror_indices`: paired Codex `event_msg(user_message)` indices updated/dropped alongside `primary_idx`
      - `kind`: harness-specific slot writer tag
      - `raw_text`: extracted user text
      - `raw_data`: primary record mapping
      - `has_non_text`: whether content contains non-text blocks (images, etc.)
      - `ts`: parsed timestamp if present
      - `sub_idx`: optional index inside Gemini `$set.messages`
      - `prev_assistant`: short tail snippet of the immediately preceding assistant text (for disambiguating short replies)
    """
    slots: list[dict[str, Any]] = []
    last_assistant = ""

    if harness == "cc":
        for idx, rec in enumerate(records):
            rtype = rec.get("type")
            if rtype == "assistant" and isinstance(msg := rec.get("message"), Mapping):
                snip = _trim_assistant_snippet(_extract_text_from_content(msg.get("content")))
                if snip:
                    last_assistant = snip
            elif rtype == "user" and isinstance(msg := rec.get("message"), Mapping):
                content = msg.get("content")
                if _content_has_tool_result(content):
                    continue
                slots.append({
                    "primary_idx": idx,
                    "mirror_indices": [],
                    "kind": "cc_user",
                    "raw_text": _extract_text_from_content(content),
                    "raw_data": rec,
                    "has_non_text": _content_has_non_text_blocks(content),
                    "ts": _record_timestamp(rec),
                    "sub_idx": None,
                    "prev_assistant": last_assistant,
                })
            elif (
                rtype == "attachment"
                and isinstance(att := rec.get("attachment"), Mapping)
                and att.get("type") == "queued_command"
                and isinstance(orig := att.get("origin"), Mapping)
                and orig.get("kind") == "human"
            ):
                prompt = att.get("prompt")
                slots.append({
                    "primary_idx": idx,
                    "mirror_indices": [],
                    "kind": "cc_queued",
                    "raw_text": _extract_text_from_content(prompt),
                    "raw_data": rec,
                    "has_non_text": _content_has_non_text_blocks(prompt),
                    "ts": _record_timestamp(rec),
                    "sub_idx": None,
                    "prev_assistant": last_assistant,
                })
        return slots

    if harness == "cx":
        pending_event: tuple[int, str, dict[str, Any], str] | None = None
        last_unpaired_resp: dict[str, Any] | None = None
        for idx, rec in enumerate(records):
            rtype = rec.get("type")
            pl = rec.get("payload")
            if not isinstance(pl, Mapping):
                continue
            if rtype == "event_msg" and pl.get("type") == "user_message":
                etxt = _extract_text_from_content(pl.get("message"))
                if (
                    pending_event is None
                    and last_unpaired_resp is not None
                    and not last_unpaired_resp["mirror_indices"]
                    and etxt.strip() == last_unpaired_resp["raw_text"].strip()
                ):
                    last_unpaired_resp["mirror_indices"].append(idx)
                    last_unpaired_resp = None
                    continue
                if pending_event is not None:
                    eidx, ptxt, erec, passist = pending_event
                    slots.append({
                        "primary_idx": eidx,
                        "mirror_indices": [],
                        "kind": "cx_event",
                        "raw_text": ptxt,
                        "raw_data": erec,
                        "has_non_text": False,
                        "ts": _record_timestamp(erec),
                        "sub_idx": None,
                        "prev_assistant": passist,
                    })
                pending_event = (idx, etxt, rec, last_assistant)
                last_unpaired_resp = None
            elif rtype == "response_item" and pl.get("type") == "message" and pl.get("role") == "user":
                content = pl.get("content")
                rtxt = _extract_text_from_content(content)
                mirrors: list[int] = []
                slot_assist = last_assistant
                if pending_event is not None:
                    eidx, etxt, erec, passist = pending_event
                    if etxt.strip() == rtxt.strip():
                        mirrors.append(eidx)
                        slot_assist = passist
                        pending_event = None
                    else:
                        slots.append({
                            "primary_idx": eidx,
                            "mirror_indices": [],
                            "kind": "cx_event",
                            "raw_text": etxt,
                            "raw_data": erec,
                            "has_non_text": False,
                            "ts": _record_timestamp(erec),
                            "sub_idx": None,
                            "prev_assistant": passist,
                        })
                        pending_event = None
                slot_obj = {
                    "primary_idx": idx,
                    "mirror_indices": mirrors,
                    "kind": "cx_response",
                    "raw_text": rtxt,
                    "raw_data": rec,
                    "has_non_text": _content_has_non_text_blocks(content),
                    "ts": _record_timestamp(rec),
                    "sub_idx": None,
                    "prev_assistant": slot_assist,
                }
                slots.append(slot_obj)
                last_unpaired_resp = slot_obj if not mirrors else None
            elif (
                (rtype == "response_item" and pl.get("type") == "message" and pl.get("role") == "assistant")
                or (rtype == "event_msg" and pl.get("type") == "agent_message")
            ):
                if pending_event is not None:
                    eidx, etxt, erec, passist = pending_event
                    slots.append({
                        "primary_idx": eidx,
                        "mirror_indices": [],
                        "kind": "cx_event",
                        "raw_text": etxt,
                        "raw_data": erec,
                        "has_non_text": False,
                        "ts": _record_timestamp(erec),
                        "sub_idx": None,
                        "prev_assistant": passist,
                    })
                    pending_event = None
                last_unpaired_resp = None
                raw_a = pl.get("content") if "content" in pl else pl.get("message")
                snip = _trim_assistant_snippet(_extract_text_from_content(raw_a))
                if snip:
                    last_assistant = snip
        if pending_event is not None:
            eidx, etxt, erec, passist = pending_event
            slots.append({
                "primary_idx": eidx,
                "mirror_indices": [],
                "kind": "cx_event",
                "raw_text": etxt,
                "raw_data": erec,
                "has_non_text": False,
                "ts": _record_timestamp(erec),
                "sub_idx": None,
                "prev_assistant": passist,
            })
        return slots

    if harness == "agy":
        for idx, rec in enumerate(records):
            if rec.get("type") == "PLANNER_RESPONSE":
                snip = _trim_assistant_snippet(_extract_text_from_content(rec.get("content")))
                if snip:
                    last_assistant = snip
            elif rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
                content = rec.get("content")
                slots.append({
                    "primary_idx": idx,
                    "mirror_indices": [],
                    "kind": "agy_user",
                    "raw_text": _extract_text_from_content(content),
                    "raw_data": rec,
                    "has_non_text": _content_has_non_text_blocks(content),
                    "ts": _record_timestamp(rec),
                    "sub_idx": None,
                    "prev_assistant": last_assistant,
                })
        return slots

    if harness == "openclaw":
        for idx, rec in enumerate(records):
            if isinstance(msg := rec.get("message"), Mapping):
                role = str(msg.get("role") or "").casefold()
                if role == "assistant":
                    snip = _trim_assistant_snippet(_extract_text_from_content(msg.get("content")))
                    if snip:
                        last_assistant = snip
                elif role in ("user", "human"):
                    content = msg.get("content")
                    if _content_has_tool_result(content):
                        continue
                    slots.append({
                        "primary_idx": idx,
                        "mirror_indices": [],
                        "kind": "openclaw_user",
                        "raw_text": _extract_text_from_content(content),
                        "raw_data": rec,
                        "has_non_text": _content_has_non_text_blocks(content),
                        "ts": _record_timestamp(rec),
                        "sub_idx": None,
                        "prev_assistant": last_assistant,
                    })
        return slots

    if harness == "hermes":
        for idx, rec in enumerate(records):
            role = str(rec.get("role") or "").casefold()
            if role == "assistant":
                snip = _trim_assistant_snippet(_extract_text_from_content(rec.get("content")))
                if snip:
                    last_assistant = snip
            elif role in ("user", "human"):
                content = rec.get("content")
                slots.append({
                    "primary_idx": idx,
                    "mirror_indices": [],
                    "kind": "hermes_user",
                    "raw_text": _extract_text_from_content(content),
                    "raw_data": rec,
                    "has_non_text": _content_has_non_text_blocks(content),
                    "ts": _record_timestamp(rec),
                    "sub_idx": None,
                    "prev_assistant": last_assistant,
                })
        return slots

    if harness == "gemini":
        for idx, rec in enumerate(records):
            if isinstance(changed := rec.get("$set"), Mapping) and isinstance(msgs := changed.get("messages"), list):
                for sidx, entry in enumerate(msgs):
                    if not isinstance(entry, Mapping):
                        continue
                    etype = str(entry.get("type") or "").casefold()
                    if etype in ("gemini", "assistant", "model"):
                        snip = _trim_assistant_snippet(_extract_text_from_content(entry.get("content")))
                        if snip:
                            last_assistant = snip
                    elif etype in ("user", "human"):
                        content = entry.get("content")
                        slots.append({
                            "primary_idx": idx,
                            "mirror_indices": [],
                            "kind": "gemini_user",
                            "raw_text": _extract_text_from_content(content),
                            "raw_data": entry,
                            "has_non_text": _content_has_non_text_blocks(content),
                            "ts": valid_session_time(entry.get("timestamp")),
                            "sub_idx": sidx,
                            "prev_assistant": last_assistant,
                        })
        return slots

    return slots


def _apply_slot_update(
    records: list[dict[str, Any]],
    slot: Mapping[str, Any],
    clean_text: str,
    msg_repro: dict[str, Any],
) -> None:
    kind = slot["kind"]
    pidx = slot["primary_idx"]
    rec = records[pidx]

    if kind == "cc_user":
        rec["message"]["content"] = _replace_text_in_content(rec["message"].get("content"), clean_text, default_block_type="text")
        rec["repro"] = msg_repro
    elif kind == "cc_queued":
        rec["attachment"]["prompt"] = _replace_text_in_content(rec["attachment"].get("prompt"), clean_text, default_block_type="text")
        rec["repro"] = msg_repro
    elif kind == "cx_response":
        rec["payload"]["content"] = _replace_text_in_content(rec["payload"].get("content"), clean_text, default_block_type="input_text")
        rec["repro"] = msg_repro
        for midx in slot["mirror_indices"]:
            records[midx]["payload"]["message"] = clean_text
    elif kind == "cx_event":
        rec["payload"]["message"] = clean_text
        rec["repro"] = msg_repro
    elif kind == "agy_user":
        rec["content"] = _replace_text_in_content(rec.get("content"), clean_text, default_block_type="text")
        rec["repro"] = msg_repro
    elif kind == "openclaw_user":
        rec["message"]["content"] = _replace_text_in_content(rec["message"].get("content"), clean_text, default_block_type="text")
        rec["repro"] = msg_repro
    elif kind == "hermes_user":
        rec["content"] = _replace_text_in_content(rec.get("content"), clean_text, default_block_type="text")
        rec["repro"] = msg_repro
    elif kind == "gemini_user":
        entry = rec["$set"]["messages"][slot["sub_idx"]]
        entry["content"] = _replace_text_in_content(entry.get("content"), clean_text, default_block_type="text")
        entry["repro"] = msg_repro


def _repair_claude_uuid_links(
    original_records: Sequence[Mapping[str, Any]],
    kept_records: list[dict[str, Any]],
    dropped_indices: set[int],
) -> None:
    """Relink `parentUuid` and `leafUuid` past removed Claude Code junk lines so conversation chains stay intact."""
    if not dropped_indices:
        return
    parent_of: dict[str, str | None] = {}
    removed_uuids: set[str] = set()
    for idx, rec in enumerate(original_records):
        u = rec.get("uuid")
        if isinstance(u, str) and u:
            pu = rec.get("parentUuid")
            parent_of[u] = pu if isinstance(pu, str) and pu else None
            if idx in dropped_indices:
                removed_uuids.add(u)
    if not removed_uuids:
        return

    def _surviving_ancestor(uid: str | None) -> str | None:
        cur = uid
        seen: set[str] = set()
        while cur and cur in removed_uuids and cur not in seen:
            seen.add(cur)
            cur = parent_of.get(cur)
        return None if (cur in removed_uuids or cur in seen) else cur

    for rec in kept_records:
        if "parentUuid" in rec and rec["parentUuid"] in removed_uuids:
            rec["parentUuid"] = _surviving_ancestor(rec["parentUuid"])
        if "leafUuid" in rec and rec["leafUuid"] in removed_uuids:
            rec["leafUuid"] = _surviving_ancestor(rec["leafUuid"])


def _chunk_llm_queue(queue: Sequence[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    """Partition `queue` into chunks bounded by both message count and character budget."""
    if not queue:
        return [[]]
    chunks: list[list[tuple[int, str]]] = []
    cur: list[tuple[int, str]] = []
    cur_chars = 0
    for idx, text in queue:
        cost = min(len(text), MAX_LLM_CLEAN_CHARS)
        if cur and (len(cur) >= MAX_CHUNK_MESSAGES or cur_chars + cost > MAX_CHUNK_CHARS):
            chunks.append(cur)
            cur = []
            cur_chars = 0
        cur.append((idx, text))
        cur_chars += cost
    if cur:
        chunks.append(cur)
    return chunks


def _valid_prior_msg_repro(slot: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return an existing valid per-message `repro` dict on `slot`, if present."""
    prior = slot["raw_data"].get("repro")
    if (
        isinstance(prior, Mapping)
        and int(prior.get("v") or 0) >= REPRO_VERSION
        and prior.get("category") in CATEGORY_SET
    ):
        return dict(prior)
    return None


def _clear_slot_repro(records: list[dict[str, Any]], slot: Mapping[str, Any]) -> None:
    if slot["kind"] == "gemini_user":
        records[slot["primary_idx"]]["$set"]["messages"][slot["sub_idx"]].pop("repro", None)
    else:
        records[slot["primary_idx"]].pop("repro", None)


def _collect_repro_provenance(
    records: Sequence[Mapping[str, Any]],
    *,
    extra_source_hashes: Sequence[str] = (),
) -> tuple[str, list[str]]:
    """Compute `(source_hash, source_hashes)` covering the input records and any prior `session-repro` provenance."""
    valid = [r for r in records if isinstance(r, Mapping)]
    if not valid:
        return "", []
    hashes: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str):
            text = val.strip()
            if text and text not in hashes:
                hashes.append(text)

    for h in extra_source_hashes:
        _add(h)

    for idx, rec in enumerate(valid):
        if rec.get("type") != REPRO_RECORD_TYPE:
            continue
        repro = rec.get("repro")
        if isinstance(repro, Mapping):
            _add(repro.get("source_hash"))
            raw_list = repro.get("source_hashes")
            if isinstance(raw_list, (list, tuple, set, frozenset)):
                for h in raw_list:
                    _add(h)
        # If new turns were appended after a prior `session-repro` record, record the hash of that
        # exact pre-resume snapshot as well so mirrors synced before resume are recognized as superseded.
        if idx < len(valid) - 1:
            _add(evidence_hash(valid[: idx + 1]))

    _add(evidence_hash(valid))
    return hashes[0], hashes


def _backup_repro_provenance(
    records: Sequence[Mapping[str, Any]],
    *,
    path: Path | None = None,
    backup_path: str | Path | None = None,
) -> list[str]:
    """Recover original pre-repro hash provenance from `backup_path` for legacy reprocessed files lacking `source_hash`."""
    has_repro = False
    has_source_hash = False
    resolved_backup = str(backup_path or "").strip()
    for rec in reversed(records):
        if not isinstance(rec, Mapping) or rec.get("type") != REPRO_RECORD_TYPE:
            continue
        repro = rec.get("repro")
        if not isinstance(repro, Mapping):
            continue
        has_repro = True
        if str(repro.get("source_hash") or "").strip():
            has_source_hash = True
        if not resolved_backup:
            cand = str(repro.get("backup_path") or "").strip()
            if cand:
                resolved_backup = cand
    if not has_repro or has_source_hash or not resolved_backup:
        return []
    bak_fp = Path(resolved_backup)
    if not bak_fp.is_file():
        return []
    try:
        bak_lines, _ = SessionHandler.read_lines(bak_fp)
    except OSError:
        return []
    if not bak_lines:
        return []

    cur_non_repro = [r for r in records if isinstance(r, Mapping) and r.get("type") != REPRO_RECORD_TYPE]
    cur_harness = normalize_harness(SessionHandler._harness(tuple(cur_non_repro[:SNIFF]))) if cur_non_repro else None
    bak_harness = normalize_harness(SessionHandler._harness(tuple(bak_lines[:SNIFF])))
    if cur_harness and bak_harness and cur_harness != bak_harness:
        return []
    if cur_harness and bak_harness:
        cur_uid = _session_metadata_from_records(cur_non_repro, cur_harness, path)["uid"]
        bak_uid = _session_metadata_from_records(bak_lines, bak_harness, bak_fp)["uid"]
        if cur_uid and bak_uid and cur_uid != bak_uid:
            return []
    return _collect_repro_provenance(bak_lines)[1]


def reprocess_jsonl_records(
    records: Sequence[Mapping[str, Any]],
    *,
    path: str | Path | None = None,
    harness: str | None = None,
    known_folders: Sequence[str] | None = None,
    dev_root: Path | None | object = _AUTO_DEV_ROOT,
    deterministic_only: bool = False,
    force: bool = False,
    model: str = DEFAULT_MODEL,
    backup_path: str | None = None,
    extra_source_hashes: Sequence[str] = (),
    llm_fn=None,
) -> dict[str, Any]:
    """Pure in-memory JSONL reprocessor: removes junk, cleans typos, categorizes user turns, consolidates folder.

    Returns `{records, session_repro, messages, counts, removed_junk, skipped_reason}`.
    """
    prev_session_repro: dict[str, Any] | None = None
    raw_list: list[dict[str, Any]] = []
    for r in records:
        if not isinstance(r, Mapping):
            continue
        if r.get("type") == REPRO_RECORD_TYPE:
            if isinstance(r.get("repro"), Mapping):
                prev_session_repro = dict(r["repro"])
            continue
        raw_list.append(copy.deepcopy(dict(r)))

    if not raw_list:
        return {
            "records": [],
            "session_repro": None,
            "messages": [],
            "counts": {},
            "removed_junk": 0,
            "skipped_reason": "empty",
        }

    resolved_harness = normalize_harness(harness) or normalize_harness(
        SessionHandler._harness(tuple(raw_list[:SNIFF]))
    )
    if not resolved_harness or resolved_harness not in SessionHandler.TURNS:
        return {
            "records": raw_list,
            "session_repro": None,
            "messages": [],
            "counts": {},
            "removed_junk": 0,
            "skipped_reason": "unrecognized_harness",
        }

    fp = Path(path) if path is not None else None
    parent_fn = SessionHandler.PARENT.get(resolved_harness)
    is_subagent = False
    if parent_fn:
        _, is_subagent = getattr(SessionHandler, parent_fn)(tuple(raw_list))
    elif resolved_harness == "agy":
        is_subagent = _is_agy_subagent(raw_list, fp)
    if is_subagent:
        return {
            "records": [copy.deepcopy(dict(r)) for r in records if isinstance(r, Mapping)],
            "session_repro": None,
            "messages": [],
            "counts": {},
            "removed_junk": 0,
            "skipped_reason": "subagent_session",
        }

    was_paginated_cx = _is_paginated_codex_stream(raw_list, resolved_harness)
    source_hash, source_hashes = _collect_repro_provenance(records, extra_source_hashes=extra_source_hashes)
    folders_catalog = tuple(known_folders) if known_folders is not None else discover_known_folders(dev_root)
    meta = _session_metadata_from_records(raw_list, resolved_harness, fp)
    raw_cwd = meta["cwd"]
    folder_info = canonicalize_folder(raw_cwd, dev_root=dev_root, known_repos=folders_catalog)
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")

    slots = _collect_user_slots(raw_list, resolved_harness)
    det_items: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]] = []
    llm_queue: list[tuple[int, str]] = []
    reply_context: dict[int, str] = {}
    all_clean_texts: list[str] = []

    for idx, slot in enumerate(slots, 1):
        prior_msg = None if force else _valid_prior_msg_repro(slot)
        det = classify_message_deterministic(
            slot["raw_text"],
            raw_data=slot["raw_data"],
            harness=resolved_harness,
            cwd=raw_cwd,
            has_non_text_blocks=bool(slot["has_non_text"]),
        )
        det_items.append((slot, det, prior_msg))
        if det["action"] == "keep" and det["text"]:
            all_clean_texts.append(det["text"])
            if prior_msg is None and not det["resolved"]:
                llm_queue.append((idx, det["text"]))
                if slot.get("prev_assistant") and len(det["text"]) <= SHORT_REPLY_CONTEXT_CHARS:
                    reply_context[idx] = str(slot["prev_assistant"])

    signals = extract_jsonl_path_signals(raw_list, all_clean_texts, folders_catalog)

    llm_by_idx: dict[int, dict[str, Any]] = {}
    llm_folder: dict[str, Any] | None = None
    used_model: str | None = None
    has_manual_override = bool(
        prev_session_repro
        and prev_session_repro.get("folder_status") == "override"
        and str(prev_session_repro.get("resolved_folder") or "").strip()
    )
    has_prior_relocation = bool(
        not force
        and prev_session_repro
        and prev_session_repro.get("folder_status") == "relocated"
        and str(prev_session_repro.get("resolved_folder") or "").strip()
    )
    need_folder_llm = (
        folder_info["is_catchall"]
        and not has_manual_override
        and not has_prior_relocation
        and (bool(all_clean_texts) or bool(signals))
    )

    should_call_llm = not deterministic_only and (bool(llm_queue) or need_folder_llm)
    if should_call_llm:
        runner = llm_fn if llm_fn is not None else reprocess_session_llm
        known_by_cf = {f.casefold(): f for f in folders_catalog}
        conf_rank = {"high": 2, "medium": 1, "low": 0}
        best_folder_score = -1
        ctx = {
            "harness": resolved_harness,
            "uid": meta["uid"],
            "title": meta["title"] or (first_line(all_clean_texts[0]) if all_clean_texts else ""),
            "raw_cwd": raw_cwd,
            "canonical_folder": folder_info["canonical_folder"],
            "is_catchall": folder_info["is_catchall"],
            "path_signals": signals,
            "reply_context": reply_context,
        }
        for chunk in _chunk_llm_queue(llm_queue):
            out = runner(ctx, chunk, folders_catalog, model=model)
            used_model = model
            for item in out.get("messages") or ():
                midx = int(item["idx"])
                cat = item.get("category")
                if cat in LLM_CATEGORY_SET:
                    llm_by_idx[midx] = {
                        "category": cat,
                        "clean_text": str(item.get("clean_text") or "").strip(),
                    }
            cand_f = out.get("folder")
            if isinstance(cand_f, Mapping):
                c_folder = str(cand_f.get("resolved_folder") or "").strip()
                c_status = str(cand_f.get("status") or "ok").strip()
                c_conf = str(cand_f.get("confidence") or "low").strip()
                matched = known_by_cf.get(c_folder.casefold()) if c_folder else None
                is_valid_reloc = (
                    c_status == "relocated"
                    and bool(matched)
                    and matched != folder_info["canonical_folder"]
                    and c_conf in ("high", "medium")
                )
                score = (10 + conf_rank.get(c_conf, 0)) if is_valid_reloc else conf_rank.get(c_conf, 0)
                if score > best_folder_score:
                    best_folder_score = score
                    llm_folder = dict(cand_f)

    dropped_indices: set[int] = set()
    gemini_dropped: dict[int, set[int]] = defaultdict(set)
    counts: Counter[str] = Counter()
    msg_summaries: list[dict[str, Any]] = []
    removed_junk = 0
    unclassified = 0

    for idx, (slot, det, prior_msg) in enumerate(det_items, 1):
        action = det["action"]
        if action == "passthrough":
            _clear_slot_repro(raw_list, slot)
            continue

        if action == "drop":
            removed_junk += 1
            if slot["kind"] == "gemini_user":
                gemini_dropped[slot["primary_idx"]].add(int(slot["sub_idx"]))
            else:
                dropped_indices.add(slot["primary_idx"])
                dropped_indices.update(slot["mirror_indices"])
            msg_summaries.append({
                "line": slot["primary_idx"] + 1,
                "action": "dropped",
                "category": "junk",
                "clean_text": "",
                "raw_text": slot["raw_text"],
                "changed": True,
                "source": "deterministic",
                "reason": det["reason"],
                "ts": slot["ts"],
            })
            continue

        # action == "keep"
        if prior_msg is not None:
            cat = str(prior_msg["category"])
            clean_txt = det["text"]
            changed = bool(prior_msg.get("changed"))
            counts[cat] += 1
            msg_summaries.append({
                "line": slot["primary_idx"] + 1,
                "action": "kept",
                "category": cat,
                "clean_text": clean_txt,
                "raw_text": det["text"],
                "changed": changed,
                "source": "preserved",
                "reason": "prior_repro",
                "ts": slot["ts"],
            })
            continue

        if det["resolved"]:
            cat = str(det["category"])
            clean_txt = det["text"]
            source = "deterministic"
            reason = det["reason"]
        elif idx in llm_by_idx:
            llm_cat = llm_by_idx[idx]["category"]
            if llm_cat == "junk":
                if slot["has_non_text"]:
                    _clear_slot_repro(raw_list, slot)
                    continue
                removed_junk += 1
                if slot["kind"] == "gemini_user":
                    gemini_dropped[slot["primary_idx"]].add(int(slot["sub_idx"]))
                else:
                    dropped_indices.add(slot["primary_idx"])
                    dropped_indices.update(slot["mirror_indices"])
                msg_summaries.append({
                    "line": slot["primary_idx"] + 1,
                    "action": "dropped",
                    "category": "junk",
                    "clean_text": "",
                    "raw_text": slot["raw_text"],
                    "changed": True,
                    "source": f"llm:{used_model}",
                    "reason": "llm_junk",
                    "ts": slot["ts"],
                })
                continue
            cat = llm_cat
            orig_txt = det["text"]
            cand_clean = llm_by_idx[idx]["clean_text"]
            if len(orig_txt) > MAX_LLM_CLEAN_CHARS or not cand_clean:
                clean_txt = orig_txt
            elif len(orig_txt) >= _CLEAN_LEN_GUARD_MIN_CHARS and (
                len(cand_clean) < int(len(orig_txt) * _CLEAN_LEN_GUARD_MIN_RATIO)
                or len(cand_clean) > int(len(orig_txt) * _CLEAN_LEN_GUARD_MAX_RATIO)
            ):
                # Reject destructive summarization/truncation or hallucinated expansion by the LLM.
                clean_txt = orig_txt
            else:
                clean_txt = cand_clean
            source = f"llm:{used_model}"
            reason = ""
        else:
            # Unresolved in deterministic_only mode (or omitted by LLM): leave untagged instead of faking "steering".
            unclassified += 1
            _clear_slot_repro(raw_list, slot)
            msg_summaries.append({
                "line": slot["primary_idx"] + 1,
                "action": "unclassified",
                "category": None,
                "clean_text": det["text"],
                "raw_text": det["text"],
                "changed": False,
                "source": "deterministic",
                "reason": "deterministic_only" if deterministic_only else "llm_omitted",
                "ts": slot["ts"],
            })
            continue

        changed = clean_txt != det["text"]
        counts[cat] += 1
        msg_repro: dict[str, Any] = {
            "v": REPRO_VERSION,
            "category": cat,
            "changed": changed,
        }
        _apply_slot_update(raw_list, slot, clean_txt, msg_repro)
        msg_summaries.append({
            "line": slot["primary_idx"] + 1,
            "action": "kept",
            "category": cat,
            "clean_text": clean_txt,
            "raw_text": det["text"],
            "changed": changed,
            "source": source,
            "reason": reason,
            "ts": slot["ts"],
        })

    # Apply Gemini sub-message removals in reverse index order
    for ridx, drop_subs in gemini_dropped.items():
        msgs_list = raw_list[ridx]["$set"]["messages"]
        raw_list[ridx]["$set"]["messages"] = [m for i, m in enumerate(msgs_list) if i not in drop_subs]

    kept_records = [rec for idx, rec in enumerate(raw_list) if idx not in dropped_indices]

    # Guard: never turn a junk-only session into an unparseable husk unrecognized by SessionHandler.
    if not kept_records or normalize_harness(SessionHandler._harness(tuple(kept_records[:SNIFF]))) != resolved_harness:
        return {
            "records": [copy.deepcopy(dict(r)) for r in records if isinstance(r, Mapping)],
            "session_repro": None,
            "messages": msg_summaries,
            "counts": dict(counts),
            "removed_junk": removed_junk,
            "skipped_reason": "junk_only_session",
        }

    if resolved_harness == "cc":
        _repair_claude_uuid_links(raw_list, kept_records, dropped_indices)

    resolved_folder = folder_info["canonical_folder"]
    folder_status = "normalized" if folder_info["normalized"] else "ok"
    folder_reason = "Mac/PC/WSL path normalization" if folder_info["normalized"] else ""
    folder_confidence = "high"

    if has_manual_override and prev_session_repro is not None:
        resolved_folder = str(prev_session_repro["resolved_folder"]).strip()
        folder_status = "override"
        folder_reason = str(prev_session_repro.get("folder_reason") or "manual override")
        folder_confidence = "high"
    elif llm_folder:
        known_by_cf = {f.casefold(): f for f in folders_catalog}
        cand_folder = str(llm_folder.get("resolved_folder") or "").strip()
        cand_status = str(llm_folder.get("status") or "ok").strip()
        cand_conf = str(llm_folder.get("confidence") or "low").strip()
        matched_known = known_by_cf.get(cand_folder.casefold()) if cand_folder else None
        if (
            cand_status == "relocated"
            and matched_known
            and matched_known != folder_info["canonical_folder"]
            and cand_conf in ("high", "medium")
        ):
            resolved_folder = matched_known
            folder_status = "relocated"
            folder_reason = str(llm_folder.get("reason") or "").strip()
            folder_confidence = cand_conf
    elif has_prior_relocation and prev_session_repro is not None:
        resolved_folder = str(prev_session_repro["resolved_folder"]).strip()
        folder_status = "relocated"
        folder_reason = str(prev_session_repro.get("folder_reason") or "")
        folder_confidence = str(prev_session_repro.get("folder_confidence") or "medium")
    elif folder_info["is_catchall"] and signals:
        top_folder, top_cnt = signals[0]
        if top_cnt >= 2:
            resolved_folder = top_folder
            folder_status = "relocated"
            folder_reason = f"mentioned {top_folder} {top_cnt}x in session (deterministic)"
            folder_confidence = "medium"

    session_title = meta["title"] or (
        first_line(
            next((m["clean_text"] for m in msg_summaries if m["action"] in ("kept", "unclassified") and m["clean_text"]), "")
        )
    )
    effective_mode = (
        "full"
        if (
            not deterministic_only
            or (
                prev_session_repro
                and prev_session_repro.get("mode") == "full"
                and unclassified == 0
                and not need_folder_llm
            )
        )
        else "deterministic"
    )
    prev_model = (
        str(prev_session_repro.get("repro_model") or prev_session_repro.get("model") or "")
        if prev_session_repro
        else ""
    )
    session_repro: dict[str, Any] = {
        "version": REPRO_VERSION,
        "mode": effective_mode,
        "harness": resolved_harness,
        "uid": meta["uid"],
        "title": session_title,
        "raw_cwd": raw_cwd,
        "decoded_path": folder_info["decoded_path"],
        "canonical_folder": folder_info["canonical_folder"],
        "resolved_folder": resolved_folder,
        "folder_status": folder_status,
        "folder_reason": folder_reason,
        "folder_confidence": folder_confidence,
        "is_catchall": folder_info["is_catchall"],
        "path_signals": [{"folder": f, "count": c} for f, c in signals],
        "user_messages": sum(counts.values()) + unclassified,
        "unclassified": unclassified,
        "removed_junk": removed_junk,
        "counts": dict(counts),
        "repro_model": used_model or (prev_model or None),
        "source_hash": source_hash,
        "source_hashes": source_hashes,
        "at": now_iso,
    }
    if has_manual_override and prev_session_repro and prev_session_repro.get("override_at"):
        session_repro["override_at"] = prev_session_repro["override_at"]
    if backup_path:
        session_repro["backup_path"] = backup_path

    kept_records.append({"type": REPRO_RECORD_TYPE, "repro": session_repro})

    if was_paginated_cx:
        for ordinal, rec in enumerate(kept_records):
            rec["ordinal"] = ordinal

    return {
        "records": kept_records,
        "session_repro": session_repro,
        "messages": msg_summaries,
        "counts": dict(counts),
        "removed_junk": removed_junk,
        "skipped_reason": None,
    }


def _parse_repro_line(raw_line: bytes) -> dict[str, Any] | None:
    if _REPRO_MARKER_BYTES not in raw_line:
        return None
    try:
        obj = json.loads(raw_line.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    if isinstance(obj, Mapping) and obj.get("type") == REPRO_RECORD_TYPE and isinstance(obj.get("repro"), Mapping):
        return dict(obj["repro"])
    return None


def _read_jsonl_repro_tail(path: str | Path) -> tuple[dict[str, Any] | None, bool]:
    """Reverse-scan `path` for its latest `session-repro` record, returning `(repro_dict, is_last_record)`.

    Fast-paths the last 64 KiB (O(1) for up-to-date files), then falls back to reverse 256 KiB raw-byte
    block scans so resumed sessions with >64 KiB appended after `session-repro` are still discovered.
    """
    fp = Path(path)
    if not fp.is_file():
        return None, False
    size = fp.stat().st_size
    if size == 0:
        return None, False

    seen_non_empty = False
    block_size = 65536
    with fp.open("rb") as fh:
        pos = size
        rest = b""
        while pos > 0:
            read_len = min(block_size, pos)
            pos -= read_len
            fh.seek(pos)
            chunk = fh.read(read_len) + rest
            lines = chunk.split(b"\n")
            rest = lines.pop(0) if pos > 0 else b""
            if _REPRO_MARKER_BYTES in chunk or not seen_non_empty:
                for raw_line in reversed(lines):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    is_last = not seen_non_empty
                    seen_non_empty = True
                    repro = _parse_repro_line(stripped)
                    if repro is not None:
                        return repro, is_last
            block_size = 262144
        if rest.strip():
            is_last = not seen_non_empty
            repro = _parse_repro_line(rest.strip())
            if repro is not None:
                return repro, is_last
    return None, False


def _cache_key_for_path(path: str | Path) -> str:
    return _real_norm(Path(path))


def _serialize_cached_messages(rows: Sequence[Mapping[str, Any]]) -> str:
    payload: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        ts = item.get("ts")
        item["ts"] = ts.isoformat() if isinstance(ts, datetime) else (str(ts) if ts else None)
        payload.append(item)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _deserialize_cached_messages(raw: str, *, path_str: str) -> list[dict[str, Any]]:
    items = json.loads(raw)
    out: list[dict[str, Any]] = []
    for row in items:
        item = dict(row)
        item["path"] = path_str
        item["ts"] = valid_session_time(item.get("ts"))
        out.append(item)
    return out


class ReproIndexCache:
    """Stat-keyed SQLite cache of `session-repro` footer metadata and extracted categorized messages."""

    def __init__(self, path: str | Path = REPRO_CACHE_PATH) -> None:
        self.path = Path(path)
        self._con: sqlite3.Connection | None = None
        self._dirty = False

    def __enter__(self) -> ReproIndexCache:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.path, timeout=30)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.execute(
            """
            CREATE TABLE IF NOT EXISTS repro_file_index (
                path TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                cache_ver INTEGER NOT NULL,
                has_repro INTEGER NOT NULL,
                repro_json TEXT,
                messages_json TEXT
            )
            """
        )
        return self

    def __exit__(self, *exc) -> None:
        if self._con is not None:
            if self._dirty:
                self._con.commit()
            self._con.close()
            self._con = None
            self._dirty = False

    def _lookup_row(self, key: str, st: os.stat_result) -> tuple[int, str | None, str | None] | None:
        assert self._con is not None
        row = self._con.execute(
            "SELECT size, mtime_ns, cache_ver, has_repro, repro_json, messages_json "
            "FROM repro_file_index WHERE path = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        size, mtime_ns, cache_ver, has_repro, repro_json, messages_json = row
        if size != st.st_size or mtime_ns != st.st_mtime_ns or cache_ver != REPRO_CACHE_VERSION:
            return None
        return int(has_repro), repro_json, messages_json

    def _store_row(
        self,
        key: str,
        st: os.stat_result,
        *,
        has_repro: int,
        repro_json: str | None,
        messages_json: str | None,
    ) -> None:
        assert self._con is not None
        self._con.execute(
            """
            INSERT INTO repro_file_index (path, size, mtime_ns, cache_ver, has_repro, repro_json, messages_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                cache_ver = excluded.cache_ver,
                has_repro = excluded.has_repro,
                repro_json = excluded.repro_json,
                messages_json = excluded.messages_json
            """,
            (key, st.st_size, st.st_mtime_ns, REPRO_CACHE_VERSION, has_repro, repro_json, messages_json),
        )
        self._dirty = True

    def get_meta(self, path: str | Path) -> dict[str, Any] | None:
        """Return cached `session-repro` metadata for `path`, tail-reading only on stat miss."""
        fp = Path(path)
        st = fp.stat()
        key = _cache_key_for_path(fp)
        hit = self._lookup_row(key, st)
        if hit is not None:
            has_repro, repro_json, _ = hit
            return json.loads(repro_json) if (has_repro and repro_json) else None
        meta = read_jsonl_repro_meta(fp)
        self._store_row(
            key,
            st,
            has_repro=1 if meta else 0,
            repro_json=json.dumps(meta, ensure_ascii=False, separators=(",", ":")) if meta else None,
            messages_json=None,
        )
        return meta

    def get_messages(
        self,
        path: str | Path,
        *,
        repro_meta: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Return all categorized messages for `path`, reading the full `.jsonl` only once per stat version."""
        fp = Path(path)
        st = fp.stat()
        key = _cache_key_for_path(fp)
        hit = self._lookup_row(key, st)
        if hit is not None:
            has_repro, repro_json, messages_json = hit
            if not has_repro:
                return []
            if messages_json is not None:
                return _deserialize_cached_messages(messages_json, path_str=str(fp))
            meta = json.loads(repro_json) if repro_json else (dict(repro_meta) if repro_meta is not None else read_jsonl_repro_meta(fp))
        else:
            meta = dict(repro_meta) if repro_meta is not None else read_jsonl_repro_meta(fp)
            if not meta:
                self._store_row(key, st, has_repro=0, repro_json=None, messages_json=None)
                return []

        rows = extract_jsonl_messages(fp, categories=CATEGORIES, repro_meta=meta)
        self._store_row(
            key,
            st,
            has_repro=1,
            repro_json=json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
            messages_json=_serialize_cached_messages(rows),
        )
        return rows


def invalidate_repro_cache(path: str | Path, *, cache_path: str | Path = REPRO_CACHE_PATH) -> None:
    """Remove any cached stat entry for `path` after an in-place rewrite or relocation."""
    cpath = Path(cache_path)
    if not cpath.is_file():
        return
    key = _cache_key_for_path(path)
    con = sqlite3.connect(cpath, timeout=5)
    try:
        con.execute("DELETE FROM repro_file_index WHERE path = ?", (key,))
        con.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        con.close()


def _resolve_repro_cache_path(cache_path: str | Path | None | object) -> Path | None:
    if cache_path is _AUTO_REPRO_CACHE:
        return REPRO_CACHE_PATH
    if cache_path is None:
        return None
    return Path(cache_path)


def read_jsonl_repro_meta(path: str | Path) -> dict[str, Any] | None:
    """Fast tail-first read of the `{"type": "session-repro", "repro": {...}}` metadata record from a `.jsonl` file."""
    repro, _ = _read_jsonl_repro_tail(path)
    return repro


def write_jsonl_atomic(
    path: str | Path,
    records: Sequence[Mapping[str, Any]],
    *,
    preserve_mtime: bool = True,
) -> None:
    """Atomically write compact UTF-8 JSONL to `path`, optionally preserving its original mtime."""
    target = Path(path)
    orig_stat = target.stat() if (preserve_mtime and target.exists()) else None
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        if orig_stat is not None:
            os.utime(target, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        invalidate_repro_cache(target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _is_file_locked(path: Path) -> bool:
    """Non-destructively probe whether another process holds an OS lock on `path`."""
    if not path.is_file():
        return False
    if os.name == "nt":
        import msvcrt

        try:
            fd = os.open(str(path), os.O_RDWR)
        except FileNotFoundError:
            return False
        except PermissionError:
            return True
        except OSError as exc:
            if getattr(exc, "winerror", None) in (32, 33):
                return True
            raise
        try:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                return False
            except OSError:
                return True
        finally:
            os.close(fd)

    import fcntl

    try:
        fd = os.open(str(path), os.O_RDWR)
        rw_opened = True
    except FileNotFoundError:
        return False
    except PermissionError:
        try:
            fd = os.open(str(path), os.O_RDONLY)
        except FileNotFoundError:
            return False
        rw_opened = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            return True
        if rw_opened:
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.lockf(fd, fcntl.LOCK_UN)
            except OSError:
                return True
        return False
    finally:
        os.close(fd)


def _pid_exists(pid: int) -> bool:
    """Return True iff `pid` is a currently alive, non-zombie process."""
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        stat_path = Path(f"/proc/{pid}/stat")
        if stat_path.exists():
            try:
                raw = stat_path.read_text(encoding="utf-8", errors="ignore")
                rparen = raw.rfind(")")
                if rparen != -1 and raw[rparen + 2 : rparen + 3] == "Z":
                    return False
            except OSError:
                pass
        return True

    if not psutil.pid_exists(pid):
        return False
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return psutil.pid_exists(pid)


def _is_harness_cli_process(name: str, cmdline: Sequence[str]) -> str | None:
    """Return canonical harness name for an interactive/server harness process, or None to ignore."""
    low_name = (name or "").strip().lower()
    stem = low_name[:-4] if low_name.endswith(".exe") else low_name
    args = [str(a) for a in (cmdline or ())]
    args_low = [a.lower() for a in args]
    if any(flag in args_low for flag in _ELECTRON_SKIP_FLAGS):
        return None
    joined = " ".join(args_low)
    exe_low = args_low[0] if args_low else low_name
    if any(
        skip in exe_low or skip in low_name
        for skip in (
            "windowsapps\\claude_",
            "chatgpt",
            "crashpad",
            "chrome-native-host",
            "codex-windows-sandbox",
            "codex-computer-use",
        )
    ):
        return None
    if "mcp-proxy" in joined:
        return None

    if stem in ("agy", "antigravity"):
        return "agy"
    if stem.startswith("language_server") and "antigravity" in joined:
        return "agy"
    if stem == "claude":
        # Exclude short-lived non-interactive `claude -p --no-session-persistence` subprocesses (e.g. session-repro Haiku)
        if "--no-session-persistence" in args_low and ("-p" in args_low or "--print" in args_low):
            return None
        return "cc"
    if stem == "codex" or stem.startswith("codex-"):
        return "cx"
    if stem == "hermes":
        return "hermes"
    if stem == "openclaw":
        return "openclaw"
    if stem == "gemini":
        return "gemini"

    if stem in ("node", "nodejs", "bun", "deno"):
        if "@anthropic-ai/claude-code" in joined or "\\claude-code\\" in joined or "/claude-code/" in joined:
            if "--no-session-persistence" in args_low and ("-p" in args_low or "--print" in args_low):
                return None
            return "cc"
        if "@openai/codex" in joined or "\\codex\\" in joined or "/codex/" in joined:
            if "host-daemon" not in joined:
                return "cx"
        if "openclaw" in joined:
            return "openclaw"
        if "@google/gemini-cli" in joined:
            return "gemini"
    if stem.startswith("python") and ("hermes" in joined and "session_repro" not in joined and "pytest" not in joined):
        if any(a.endswith("hermes") or a.endswith("hermes.py") or a == "hermes_agent" for a in args_low[1:4]):
            return "hermes"
    return None


def _extract_uuids_from_cmdline(cmdline: Sequence[str]) -> list[str]:
    """Extract session UUIDs passed via explicit CLI session flags/subcommands."""
    found: list[str] = []
    args = [str(a) for a in (cmdline or ())]
    for idx, arg in enumerate(args):
        low = arg.lower()
        if "=" in arg:
            flag, val = arg.split("=", 1)
            if flag.lower() in _SESSION_CLI_FLAGS:
                for m in _UUID_RE.findall(val):
                    found.append(m.lower())
        elif low in _SESSION_CLI_FLAGS or low in _SESSION_CLI_SUBCMDS:
            if idx + 1 < len(args):
                for m in _UUID_RE.findall(args[idx + 1]):
                    found.append(m.lower())
    return list(dict.fromkeys(found))


def _extract_uuids_from_open_path(path_str: str) -> list[str]:
    """Extract session UUIDs from open-file handles pointing to harness session state or transcripts."""
    norm = str(path_str or "").replace("\\", "/")
    low = norm.lower()
    is_session_file = (
        low.endswith(".jsonl")
        or ("/presence/" in low and low.endswith(".lock"))
        or ("/conversations/" in low and (low.endswith(".db") or low.endswith(".db-wal") or low.endswith(".db-shm")))
        or "/brain/" in low
        or "/thread-writer-locks/" in low
    )
    if not is_session_file:
        return []
    return list(dict.fromkeys(m.lower() for m in _UUID_RE.findall(norm)))


def _infer_harness_roots_from_path(fp: Path) -> dict[str, Path | None]:
    """Infer sibling Antigravity, Claude, and Codex root directories directly from a transcript path."""
    parts_low = [p.lower() for p in fp.parts]
    agy_root: Path | None = None
    claude_root: Path | None = None
    codex_root: Path | None = None
    for idx, part in enumerate(parts_low):
        if part == "brain" and idx > 0 and idx + 1 < len(parts_low) and _UUID_RE.fullmatch(fp.parts[idx + 1]):
            agy_root = Path(*fp.parts[:idx])
        elif part == "projects" and idx > 0:
            claude_root = Path(*fp.parts[:idx])
        elif part == "sessions" and idx > 0:
            cand = Path(*fp.parts[:idx])
            if (cand / "thread-writer-locks").is_dir() or cand.name.lower() == ".codex":
                codex_root = cand
    return {"agy": agy_root, "cc": claude_root, "cx": codex_root}


def _candidate_uids_from_path(fp: Path, uid: str | None = None) -> list[str]:
    """Return lowercased session UUID candidates derived from explicit `uid` and path segments."""
    out: list[str] = []
    if uid:
        norm, _, _, _ = normalize_session_uid(uid)
        if norm:
            out.append(norm.lower())
    for segment in (fp.name, fp.parent.name):
        for m in _UUID_RE.findall(segment):
            out.append(m.lower())
    parts = fp.parts
    for idx, part in enumerate(parts):
        if part.lower() == "brain" and idx + 1 < len(parts) and _UUID_RE.fullmatch(parts[idx + 1]):
            out.append(parts[idx + 1].lower())
    return list(dict.fromkeys(out))


def _scan_agy_root_active(agy_root: Path) -> dict[str, str]:
    """Detect active Antigravity sessions under `agy_root` via OS presence locks and `conversation_summaries.db`."""
    active: dict[str, str] = {}
    presence_dir = agy_root / "presence"
    if presence_dir.is_dir():
        for lock_file in presence_dir.glob("*.lock"):
            m = _UUID_RE.fullmatch(lock_file.stem)
            if m and _is_file_locked(lock_file):
                active[m.group(0).lower()] = f"agy_presence_lock:{lock_file.name}"

    summary_db = agy_root / "conversation_summaries.db"
    if summary_db.is_file():
        con = sqlite3.connect(f"file:{summary_db}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = con.execute(
                "SELECT conversation_id, status, not_fully_idle "
                "FROM conversation_summaries "
                "WHERE status = 'CASCADE_RUN_STATUS_RUNNING' OR not_fully_idle != 0"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        finally:
            con.close()
        for cid, status, not_idle in rows:
            uid = str(cid or "").strip().lower()
            if uid and uid not in active:
                lbl = str(status or "").strip() or ("not_fully_idle" if not_idle else "running")
                active[uid] = f"agy_summary:{lbl}"
    return active


def _scan_claude_root_active(claude_root: Path) -> dict[str, str]:
    """Detect active Claude Code CLI sessions via `<claude_root>/sessions/<pid>.json` with live PID verification."""
    active: dict[str, str] = {}
    sessions_dir = claude_root / "sessions"
    if not sessions_dir.is_dir():
        return active
    for meta_file in sessions_dir.glob("*.json"):
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, Mapping):
            continue
        raw_pid = data.get("pid")
        if raw_pid is None and meta_file.stem.isdigit():
            raw_pid = int(meta_file.stem)
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if not _pid_exists(pid):
            continue
        sid = str(data.get("sessionId") or data.get("session_id") or "").strip().lower()
        if sid and _UUID_RE.fullmatch(sid):
            active[sid] = f"claude_session_pid:{pid}"
    return active


def _scan_codex_root_active(codex_root: Path) -> dict[str, str]:
    """Detect active Codex writers via OS locks in `<codex_root>/thread-writer-locks/`."""
    active: dict[str, str] = {}
    locks_dir = codex_root / "thread-writer-locks"
    if not locks_dir.is_dir():
        return active
    for lock_file in locks_dir.iterdir():
        if not lock_file.is_file():
            continue
        m = _UUID_RE.search(lock_file.name)
        if m and _is_file_locked(lock_file):
            active[m.group(0).lower()] = f"codex_writer_lock:{lock_file.name}"
    return active


def _scan_agy_uid_summary_active(agy_root: Path, uids: Sequence[str]) -> str | None:
    """Point-lookup whether any `uid` in `uids` is marked running or not-fully-idle in `conversation_summaries.db`."""
    if not uids:
        return None
    summary_db = agy_root / "conversation_summaries.db"
    if not summary_db.is_file():
        return None
    placeholders = ",".join("?" for _ in uids)
    con = sqlite3.connect(f"file:{summary_db}?mode=ro", uri=True, timeout=1.0)
    try:
        rows = con.execute(
            f"SELECT conversation_id, status, not_fully_idle "
            f"FROM conversation_summaries "
            f"WHERE lower(conversation_id) IN ({placeholders}) "
            f"AND (status = 'CASCADE_RUN_STATUS_RUNNING' OR not_fully_idle != 0)",
            [u.lower() for u in uids],
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    for _, status, not_idle in rows:
        lbl = str(status or "").strip() or ("not_fully_idle" if not_idle else "running")
        return f"agy_summary:{lbl}"
    return None


_HARNESS_CANDIDATE_STEMS = frozenset({
    "agy",
    "antigravity",
    "claude",
    "codex",
    "hermes",
    "openclaw",
    "gemini",
    "node",
    "nodejs",
    "bun",
    "deno",
})


def _is_candidate_proc_name(name: str) -> bool:
    """Fast name-only prefilter before touching `proc.cmdline()` / `proc.open_files()` on Windows."""
    low = (name or "").strip().lower()
    stem = low[:-4] if low.endswith(".exe") else low
    if stem in _HARNESS_CANDIDATE_STEMS:
        return True
    if stem.startswith(("codex-windows-sandbox", "codex-computer-use", "codex-chrome-native-host")):
        return False
    return stem.startswith(("codex-", "language_server", "python"))


def _scan_running_harness_processes() -> dict[str, str]:
    """Detect active session UUIDs from running harness CLI processes (cmdline flags + open session files)."""
    try:
        import psutil
    except ImportError:
        return {}

    active: dict[str, str] = {}
    my_pid = os.getpid()
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pid = proc.info["pid"]
            if pid == my_pid:
                continue
            name = proc.info["name"] or ""
            if not _is_candidate_proc_name(name):
                continue
            cmdline = proc.cmdline()
            harness = _is_harness_cli_process(name, cmdline)
            if not harness:
                continue
            for uid in _extract_uuids_from_cmdline(cmdline):
                if uid not in active:
                    active[uid] = f"proc_cmd:{harness}:{pid}"
            try:
                open_files = proc.open_files()
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                open_files = ()
            for of in open_files:
                for uid in _extract_uuids_from_open_path(of.path):
                    if uid not in active:
                        active[uid] = f"proc_open:{harness}:{pid}"
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return active


def discover_active_session_ids(
    *,
    home: Path | None = None,
    agy_roots: Sequence[str | Path] | None = None,
    claude_roots: Sequence[str | Path] | None = None,
    codex_roots: Sequence[str | Path] | None = None,
    check_processes: bool = True,
    check_env: bool = True,
) -> dict[str, str]:
    """Discover currently active session UUIDs on this host across Antigravity, Claude Code, Codex, and sibling CLIs.

    Returns `{uid_lower: reason}` combining:
    - Antigravity OS-locked `presence/<uid>.lock` files and non-idle `conversation_summaries.db` rows
    - Claude Code `<claude_root>/sessions/<pid>.json` entries whose PID is alive
    - Codex OS-locked `thread-writer-locks/<uid>*` files
    - Running harness CLI processes (`psutil` cmdline session flags and open transcript/lock/DB handles)
    - Active harness environment variables (`CLAUDE_SESSION_ID`, `CODEX_THREAD_ID`, `AGY_CONVERSATION_ID`, `GEMINI_SESSION_ID`)
    """
    base_home = Path(home) if home is not None else Path.home()
    active: dict[str, str] = {}

    a_roots: list[Path] = [
        base_home / ".gemini" / "antigravity",
        base_home / ".gemini" / "antigravity-cli",
        *(Path(p) for p in (agy_roots or ())),
    ]
    seen_roots: set[str] = set()
    for root in a_roots:
        if not root.is_dir():
            continue
        rk = _real_norm(root)
        if rk in seen_roots:
            continue
        seen_roots.add(rk)
        for uid, why in _scan_agy_root_active(root).items():
            if uid not in active:
                active[uid] = why

    c_roots: list[Path] = [base_home / ".claude", *(Path(p) for p in (claude_roots or ()))]
    seen_c: set[str] = set()
    for root in c_roots:
        if not root.is_dir():
            continue
        rk = _real_norm(root)
        if rk in seen_c:
            continue
        seen_c.add(rk)
        for uid, why in _scan_claude_root_active(root).items():
            if uid not in active:
                active[uid] = why

    x_roots: list[Path] = [base_home / ".codex", *(Path(p) for p in (codex_roots or ()))]
    seen_x: set[str] = set()
    for root in x_roots:
        if not root.is_dir():
            continue
        rk = _real_norm(root)
        if rk in seen_x:
            continue
        seen_x.add(rk)
        for uid, why in _scan_codex_root_active(root).items():
            if uid not in active:
                active[uid] = why

    if check_processes:
        for uid, why in _scan_running_harness_processes().items():
            if uid not in active:
                active[uid] = why

    if check_env:
        for env_var in _ACTIVE_ENV_VARS:
            if env_var not in os.environ:
                continue
            raw = os.environ[env_var]
            if not raw:
                continue
            for m in _UUID_RE.findall(raw):
                uid = m.lower()
                if uid not in active:
                    active[uid] = f"env:{env_var}"

    return active


def _companion_stats(fp: Path) -> tuple[tuple[str, int, int], ...]:
    """Snapshot `(name, mtime_ns, size)` for live companion DB/WAL files alongside `fp` (e.g. Antigravity)."""
    roots = _infer_harness_roots_from_path(fp)
    agy_root = roots["agy"]
    if agy_root is None:
        return ()
    uids = _candidate_uids_from_path(fp)
    if not uids:
        return ()
    uid = uids[0]
    conv_dir = agy_root / "conversations"
    if not conv_dir.is_dir():
        return ()
    snap: list[tuple[str, int, int]] = []
    for suffix in (".db", ".db-wal"):
        cand = conv_dir / f"{uid}{suffix}"
        if cand.is_file():
            try:
                st = cand.stat()
            except OSError:
                continue
            snap.append((cand.name, st.st_mtime_ns, st.st_size))
    return tuple(snap)


def _sniff_content_uids(lines: Sequence[Mapping[str, Any]]) -> list[str]:
    """Quickly pull session UUID candidates from the opening JSONL lines."""
    found: list[str] = []
    for rec in lines[:SNIFF]:
        for key in ("sessionId", "session_id", "conversation_id"):
            val = rec.get(key)
            if isinstance(val, str) and _UUID_RE.fullmatch(val.strip()):
                found.append(val.strip().lower())
        payload = rec.get("payload")
        if isinstance(payload, Mapping):
            for key in ("id", "session_id", "thread_id"):
                val = payload.get(key)
                if isinstance(val, str) and _UUID_RE.fullmatch(val.strip()):
                    found.append(val.strip().lower())
    return list(dict.fromkeys(found))


def is_session_file_active(
    path: str | Path,
    *,
    uid: str | None = None,
    active_ids: Mapping[str, str] | None = None,
    min_age_minutes: float = 0.0,
    check_processes: bool = True,
    check_env: bool = True,
) -> str | None:
    """Return a reason string if `path` belongs to a currently active session, or None if safe to reprocess."""
    fp = Path(path)
    uids = _candidate_uids_from_path(fp, uid=uid)
    inferred = _infer_harness_roots_from_path(fp)

    # 1. Fast O(1) direct sibling lock / DB / session-PID checks for `fp`'s own root
    agy_root = inferred["agy"]
    if agy_root is not None and uids:
        for cand_uid in uids:
            lock_file = agy_root / "presence" / f"{cand_uid}.lock"
            if _is_file_locked(lock_file):
                return f"agy_presence_lock:{lock_file.name}"
        summary_why = _scan_agy_uid_summary_active(agy_root, uids)
        if summary_why:
            return summary_why

    claude_root = inferred["cc"]
    if claude_root is not None and (claude_root / "sessions").is_dir():
        cc_active = _scan_claude_root_active(claude_root)
        for cand_uid in uids:
            if cand_uid in cc_active:
                return cc_active[cand_uid]

    codex_root = inferred["cx"]
    if codex_root is not None and (codex_root / "thread-writer-locks").is_dir():
        cx_active = _scan_codex_root_active(codex_root)
        for cand_uid in uids:
            if cand_uid in cx_active:
                return cx_active[cand_uid]

    # 2. Match against precomputed or freshly discovered host-wide active IDs (processes, locks, DBs, env)
    resolved_active = (
        active_ids
        if active_ids is not None
        else discover_active_session_ids(
            agy_roots=[agy_root] if agy_root is not None else None,
            claude_roots=[claude_root] if claude_root is not None else None,
            codex_roots=[codex_root] if codex_root is not None else None,
            check_processes=check_processes,
            check_env=check_env,
        )
    )
    for cand_uid in uids:
        if cand_uid in resolved_active:
            return resolved_active[cand_uid]

    # 3. Recency guard on transcript and companion Antigravity DB/WAL files
    min_age_sec = max(0.0, float(min_age_minutes)) * 60.0
    if min_age_sec > 0.0 and fp.is_file():
        now_ts = datetime.now(UTC).timestamp()
        try:
            age_sec = now_ts - fp.stat().st_mtime
        except OSError:
            age_sec = min_age_sec
        if age_sec < min_age_sec:
            return f"recent_mtime:{max(0, int(age_sec))}s"
        if agy_root is not None and uids:
            conv_dir = agy_root / "conversations"
            for suffix in (".db", ".db-wal"):
                cand = conv_dir / f"{uids[0]}{suffix}"
                if cand.is_file():
                    try:
                        db_age = now_ts - cand.stat().st_mtime
                    except OSError:
                        continue
                    if db_age < min_age_sec:
                        return f"recent_agy_db:{max(0, int(db_age))}s"
    return None


def backup_jsonl_file(path: str | Path, backup_dir: str | Path) -> Path:
    """Copy `path` verbatim into `backup_dir/<parent>/<name>`, disambiguating Antigravity transcripts by UUID."""
    src = Path(path)
    root = Path(backup_dir)
    inferred_agy = _infer_harness_roots_from_path(src)["agy"]
    if inferred_agy is not None and src.name.casefold() in ("transcript.jsonl", "transcript_full.jsonl"):
        uids = _candidate_uids_from_path(src)
        rel = Path("agy") / uids[0] / src.name if uids else (Path(src.parent.name) / src.name)
    else:
        rel = Path(src.parent.name) / src.name if src.parent.name else Path(src.name)
    dst = root / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        if filecmp.cmp(src, dst, shallow=False):
            return dst
        digest = evidence_hash(src.read_bytes()).split(":", 1)[1][:8]
        cand = dst.with_name(f"{dst.stem}.{digest}{dst.suffix}")
        n = 1
        while cand.exists() and not filecmp.cmp(src, cand, shallow=False):
            cand = dst.with_name(f"{dst.stem}.{digest}.{n}{dst.suffix}")
            n += 1
        dst = cand
    shutil.copy2(src, dst)
    return dst


def reprocess_jsonl_file(
    path: str | Path,
    *,
    backup_dir: str | Path | None = None,
    known_folders: Sequence[str] | None = None,
    dev_root: Path | None | object = _AUTO_DEV_ROOT,
    deterministic_only: bool = False,
    force: bool = False,
    dry_run: bool = False,
    model: str = DEFAULT_MODEL,
    preserve_mtime: bool = True,
    skip_active: bool = True,
    active_ids: Mapping[str, str] | None = None,
    min_age_minutes: float = 0.0,
    llm_fn=None,
) -> dict[str, Any]:
    """Reprocess one `.jsonl` session file on disk (with optional verbatim backup and atomic rewrite)."""
    fp = Path(path)
    orig_stat = fp.stat()
    orig_comp = _companion_stats(fp)

    def _active_skip(why: str, *, harness: str | None = None, uid: str | None = None) -> dict[str, Any]:
        uids = _candidate_uids_from_path(fp, uid=uid)
        return {
            "status": "skipped_active",
            "active_reason": why,
            "path": str(fp),
            "harness": harness,
            "uid": uids[0] if uids else fp.stem,
            "session_repro": None,
            "messages": [],
            "counts": {},
            "removed_junk": 0,
            "backup_path": None,
            "dry_run": dry_run,
        }

    resolved_active = active_ids
    if skip_active:
        if resolved_active is None:
            inferred = _infer_harness_roots_from_path(fp)
            resolved_active = discover_active_session_ids(
                agy_roots=[inferred["agy"]] if inferred["agy"] is not None else None,
                claude_roots=[inferred["cc"]] if inferred["cc"] is not None else None,
                codex_roots=[inferred["cx"]] if inferred["cx"] is not None else None,
            )
        active_why = is_session_file_active(
            fp,
            active_ids=resolved_active,
            min_age_minutes=min_age_minutes,
        )
        if active_why:
            return _active_skip(active_why)

    prev_repro, is_tail = _read_jsonl_repro_tail(fp)
    if prev_repro and is_tail and not force:
        prev_ver = int(prev_repro.get("version") or 0)
        prev_mode = str(prev_repro.get("mode") or "")
        already_done = prev_ver >= REPRO_VERSION and (
            prev_mode == "full" or (deterministic_only and prev_mode == "deterministic")
        )
        if already_done:
            has_source_hash = bool(str(prev_repro.get("source_hash") or "").strip())
            bak_cand = str(prev_repro.get("backup_path") or "").strip()
            if not has_source_hash and bak_cand and Path(bak_cand).is_file():
                lines, _ = SessionHandler.read_lines(fp)
                bak_hashes = _backup_repro_provenance(lines, path=fp, backup_path=bak_cand)
                if bak_hashes and lines and lines[-1].get("type") == REPRO_RECORD_TYPE and isinstance(lines[-1].get("repro"), Mapping):
                    source_hash, source_hashes = _collect_repro_provenance(lines, extra_source_hashes=bak_hashes)
                    updated_repro = dict(lines[-1]["repro"])
                    updated_repro["source_hash"] = source_hash
                    updated_repro["source_hashes"] = source_hashes
                    lines[-1] = {**lines[-1], "repro": updated_repro}
                    if not dry_run:
                        if skip_active:
                            cur_stat = fp.stat()
                            if (cur_stat.st_mtime_ns, cur_stat.st_size) != (orig_stat.st_mtime_ns, orig_stat.st_size):
                                return _active_skip(
                                    "modified_during_repro",
                                    harness=updated_repro.get("harness"),
                                    uid=updated_repro.get("uid"),
                                )
                        write_jsonl_atomic(fp, lines, preserve_mtime=preserve_mtime)
                    return {
                        "status": "ok",
                        "path": str(fp),
                        "harness": updated_repro.get("harness"),
                        "uid": updated_repro.get("uid"),
                        "session_repro": updated_repro,
                        "messages": [],
                        "counts": dict(updated_repro.get("counts") or {}),
                        "removed_junk": 0,
                        "backup_path": bak_cand,
                        "dry_run": dry_run,
                    }
            return {
                "status": "skipped_already_reprocessed",
                "path": str(fp),
                "harness": prev_repro.get("harness"),
                "uid": prev_repro.get("uid"),
                "session_repro": prev_repro,
                "messages": [],
                "counts": dict(prev_repro.get("counts") or {}),
                "removed_junk": 0,
                "backup_path": prev_repro.get("backup_path"),
                "dry_run": dry_run,
            }

    lines, _ = SessionHandler.read_lines(fp)
    if skip_active and lines:
        for content_uid in _sniff_content_uids(lines):
            active_why = is_session_file_active(
                fp,
                uid=content_uid,
                active_ids=resolved_active,
                min_age_minutes=min_age_minutes,
            )
            if active_why:
                return _active_skip(active_why, uid=content_uid)

    existing_backup = str(prev_repro.get("backup_path") or "") if prev_repro else ""
    if not existing_backup:
        for rec in reversed(lines):
            if rec.get("type") == REPRO_RECORD_TYPE and isinstance(rec.get("repro"), Mapping):
                cand = str(rec["repro"].get("backup_path") or "")
                if cand:
                    existing_backup = cand
                    break
    if existing_backup and not Path(existing_backup).is_file():
        existing_backup = ""

    backup_hashes = _backup_repro_provenance(lines, path=fp, backup_path=existing_backup or None)
    res = reprocess_jsonl_records(
        lines,
        path=fp,
        known_folders=known_folders,
        dev_root=dev_root,
        deterministic_only=deterministic_only,
        force=force,
        model=model,
        backup_path=existing_backup or None,
        extra_source_hashes=backup_hashes,
        llm_fn=llm_fn,
    )
    if res["skipped_reason"]:
        return {
            "status": f"skipped_{res['skipped_reason']}",
            "path": str(fp),
            "harness": None,
            "uid": None,
            "session_repro": None,
            "messages": res["messages"],
            "counts": res["counts"],
            "removed_junk": res["removed_junk"],
            "backup_path": existing_backup or None,
            "dry_run": dry_run,
        }

    srepro = res["session_repro"]
    used_backup = existing_backup or None
    if not dry_run:
        if skip_active:
            cur_stat = fp.stat()
            if (cur_stat.st_mtime_ns, cur_stat.st_size) != (orig_stat.st_mtime_ns, orig_stat.st_size) or _companion_stats(fp) != orig_comp:
                return _active_skip(
                    "modified_during_repro",
                    harness=srepro["harness"],
                    uid=srepro["uid"],
                )
            recheck_why = is_session_file_active(
                fp,
                uid=srepro["uid"],
                active_ids=resolved_active,
                min_age_minutes=min_age_minutes,
            )
            if recheck_why:
                return _active_skip(
                    recheck_why,
                    harness=srepro["harness"],
                    uid=srepro["uid"],
                )
        if backup_dir is not None and not used_backup:
            used_backup = str(backup_jsonl_file(fp, backup_dir))
            srepro["backup_path"] = used_backup
            res["records"][-1]["repro"]["backup_path"] = used_backup
        write_jsonl_atomic(fp, res["records"], preserve_mtime=preserve_mtime)

    return {
        "status": "ok",
        "path": str(fp),
        "harness": srepro["harness"],
        "uid": srepro["uid"],
        "session_repro": srepro,
        "messages": res["messages"],
        "counts": res["counts"],
        "removed_junk": res["removed_junk"],
        "backup_path": used_backup,
        "dry_run": dry_run,
    }


def _real_norm(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path.absolute()))


def discover_default_session_roots(*, scope: str = "local") -> tuple[Path, ...]:
    """Return configured session transcript roots on this host (`scope`: `local`, `sd`, or `all`)."""
    from .. import detect_os, glob, glob_list

    if scope not in ("local", "sd", "all"):
        raise ValueError(f"unknown scope {scope!r}; expected 'local', 'sd', or 'all'")

    home = Path.home()
    candidates: list[Path] = []
    if scope in ("local", "all"):
        candidates.extend([
            home / glob("management/harness/harnesses/cc/sessions"),
            home / glob("management/harness/harnesses/cx/sessions"),
            home / glob("management/harness/harnesses/agy/sessions"),
            home / glob("management/harness/harnesses/agy/cli_sessions"),
        ])
    if scope in ("sd", "all"):
        platform = detect_os().value
        sd_root = Path(glob("locations/sd-agents")[f"local/{platform}"])
        for rel in glob_list("management/sessions/sessions_clean/sd_roots"):
            candidates.append(sd_root / rel)

    out: list[Path] = []
    seen: set[str] = set()
    for root in candidates:
        if not root.is_dir():
            continue
        rk = _real_norm(root)
        if rk not in seen:
            seen.add(rk)
            out.append(root)
    return tuple(out)


def discover_jsonl_files(
    roots: Sequence[str | Path],
    *,
    since: str | None = None,
    session_uids: Sequence[str] | None = None,
    min_age_minutes: float = 0.0,
    limit: int | None = None,
) -> list[Path]:
    """Discover candidate `.jsonl` session files under explicit file or directory `roots`, newest-first."""
    cutoff = _parse_since_cutoff(since)
    now_ts = datetime.now(UTC).timestamp()
    min_age_sec = max(0.0, float(min_age_minutes)) * 60.0
    uid_filters = [u.strip().casefold() for u in (session_uids or ()) if u and u.strip()]

    found: list[tuple[float, Path]] = []
    seen: set[str] = set()

    def _consider(fp: Path, *, explicit: bool, base_root: Path | None = None) -> None:
        if not fp.is_file():
            return
        name_low = fp.name.casefold()
        if not name_low.endswith(".jsonl") or name_low in IGNORED_JSONL_NAMES:
            return
        if not explicit and base_root is not None:
            try:
                rel_parts = fp.relative_to(base_root).parts[:-1]
            except ValueError:
                rel_parts = fp.parts[:-1]
            if any(part.casefold() in EXCLUDED_SCAN_DIRS for part in rel_parts):
                return
        rk = _real_norm(fp)
        if rk in seen:
            return
        try:
            st = fp.stat()
        except OSError:
            return
        if st.st_size == 0:
            return
        if not explicit:
            if cutoff is not None and st.st_mtime < cutoff.timestamp():
                return
            if min_age_sec > 0 and (now_ts - st.st_mtime) < min_age_sec:
                return
        if uid_filters:
            hay = f"{fp.stem} {fp.parent.name}".casefold()
            uuids = [u.casefold() for u in _UUID_RE.findall(str(fp))]
            if not any(f in hay or any(u.startswith(f) for u in uuids) for f in uid_filters):
                return
        seen.add(rk)
        found.append((st.st_mtime, fp))

    for root in roots:
        p = Path(root)
        if p.is_file():
            _consider(p, explicit=True)
        elif p.is_dir():
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames[:] = [d for d in dirnames if d.casefold() not in EXCLUDED_SCAN_DIRS]
                dir_p = Path(dirpath)
                lower_names = {fname.casefold(): fname for fname in filenames}
                skip_full_agy = (
                    "transcript.jsonl" in lower_names
                    and (dir_p / lower_names["transcript.jsonl"]).is_file()
                    and (dir_p / lower_names["transcript.jsonl"]).stat().st_size > 0
                )
                for fname in filenames:
                    low = fname.casefold()
                    if not low.endswith(".jsonl"):
                        continue
                    if skip_full_agy and low == "transcript_full.jsonl":
                        continue
                    _consider(dir_p / fname, explicit=False, base_root=p)

    found.sort(key=lambda pair: (-pair[0], str(pair[1]).casefold()))
    paths = [fp for _, fp in found]
    return paths[: max(0, int(limit))] if limit is not None else paths


def canonical_folder_to_local_path(
    canonical_folder: str,
    *,
    dev_root: Path | None | object = _AUTO_DEV_ROOT,
    sd_agents_root: Path | None = None,
) -> Path | None:
    """Resolve a canonical logical folder (`RAN/Hosts`, `gppu`, `SD.agents`) to an existing local path on this host."""
    folder = str(canonical_folder or "").strip().strip("/")
    if not folder or folder in CATCHALL_FOLDERS:
        return None
    low = folder.casefold()

    if low == "sd.agents" or low.startswith("sd.agents/"):
        base = sd_agents_root
        if base is None and os.name == "nt" and Path(r"D:\SD.agents").is_dir():
            base = Path(r"D:\SD.agents")
        if base is None:
            return None
        tail = folder[len("SD.agents") :].lstrip("/")
        cand = base / tail if tail else base
        return cand if cand.is_dir() else None

    if low.startswith(("work/", "projects/")):
        if os.name == "nt":
            cand = Path("D:/") / folder
            return cand if cand.is_dir() else None
        cand = Path.home() / folder
        return cand if cand.is_dir() else None

    resolved_dev = _resolve_dev_root(dev_root)
    if resolved_dev is not None:
        cand = resolved_dev / folder
        if cand.is_dir():
            return cand
    home_cand = Path.home() / folder
    if home_cand.is_dir():
        return home_cand
    return None


def relocate_claude_session_file(
    path: str | Path,
    target_folder: str,
    *,
    dev_root: Path | None | object = _AUTO_DEV_ROOT,
    sd_agents_root: Path | None = None,
    dry_run: bool = False,
    preserve_mtime: bool = True,
    skip_active: bool = True,
    active_ids: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Relocate a Claude Code `.jsonl` session (plus companion `<uid>/` dir) into the target project slug folder."""
    src = Path(path)
    if not src.is_file():
        raise FileNotFoundError(f"session file not found: {src}")
    projects_root = src.parent.parent
    if projects_root.name.casefold() != "projects":
        raise ValueError(f"{src}: only Claude Code files under a `projects/<slug>/` directory can be relocated")

    local_target = canonical_folder_to_local_path(target_folder, dev_root=dev_root, sd_agents_root=sd_agents_root)
    if local_target is None:
        raise ValueError(f"cannot resolve target folder {target_folder!r} to an existing local directory")

    slug = encode_claude_slug(local_target)
    existing_dirs = {d.name.casefold(): d for d in projects_root.iterdir() if d.is_dir()}
    dst_dir = existing_dirs.get(slug.casefold(), projects_root / slug)
    dst = dst_dir / src.name
    if _real_norm(src) == _real_norm(dst):
        return {"status": "noop", "src": str(src), "dst": str(dst), "target_cwd": str(local_target)}
    if dst.exists():
        raise FileExistsError(f"destination already exists: {dst}")

    if skip_active:
        active_why = is_session_file_active(src, active_ids=active_ids)
        if active_why:
            return {
                "status": "skipped_active",
                "active_reason": active_why,
                "src": str(src),
                "dst": str(dst),
                "target_cwd": str(local_target),
                "companion_moved": False,
            }

    companion_src = src.parent / src.stem
    companion_dst = dst_dir / src.stem
    move_companion = companion_src.is_dir() and not companion_dst.exists()

    if not dry_run:
        orig_stat = src.stat()
        lines, _ = SessionHandler.read_lines(src)
        backup_hashes = _backup_repro_provenance(lines, path=src)
        source_hash, source_hashes = _collect_repro_provenance(lines, extra_source_hashes=backup_hashes)
        has_repro = any(r.get("type") == REPRO_RECORD_TYPE and isinstance(r.get("repro"), Mapping) for r in lines)
        orig_meta = _session_metadata_from_records(lines, "cc", src) if (lines and not has_repro) else None
        target_cwd_str = str(local_target)
        for rec in lines:
            if isinstance(rec.get("cwd"), str) and rec["cwd"].strip():
                rec["cwd"] = target_cwd_str
            if rec.get("type") == REPRO_RECORD_TYPE and isinstance(rec.get("repro"), Mapping):
                rec["repro"]["relocated_from"] = str(src)
                rec["repro"]["resolved_folder"] = target_folder
                if source_hash:
                    rec["repro"]["source_hash"] = source_hash
                    rec["repro"]["source_hashes"] = source_hashes
        if lines and not has_repro and orig_meta is not None:
            finfo = canonicalize_folder(orig_meta["cwd"], dev_root=dev_root)
            lines.append({
                "type": REPRO_RECORD_TYPE,
                "repro": {
                    "version": REPRO_VERSION,
                    "mode": "relocate",
                    "harness": "cc",
                    "uid": orig_meta["uid"],
                    "title": orig_meta["title"],
                    "raw_cwd": orig_meta["cwd"],
                    "decoded_path": finfo["decoded_path"],
                    "canonical_folder": finfo["canonical_folder"],
                    "resolved_folder": target_folder,
                    "folder_status": "relocated",
                    "folder_reason": "relocated Claude session file",
                    "folder_confidence": "high",
                    "is_catchall": finfo["is_catchall"],
                    "counts": {},
                    "removed_junk": 0,
                    "relocated_from": str(src),
                    "source_hash": source_hash,
                    "source_hashes": source_hashes,
                    "at": datetime.now(UTC).isoformat(timespec="seconds"),
                },
            })
        if skip_active:
            cur_stat = src.stat()
            if (cur_stat.st_mtime_ns, cur_stat.st_size) != (orig_stat.st_mtime_ns, orig_stat.st_size):
                return {
                    "status": "skipped_active",
                    "active_reason": "modified_during_relocate",
                    "src": str(src),
                    "dst": str(dst),
                    "target_cwd": str(local_target),
                    "companion_moved": False,
                }
        dst_dir.mkdir(parents=True, exist_ok=True)
        write_jsonl_atomic(dst, lines, preserve_mtime=False)
        if preserve_mtime:
            os.utime(dst, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        src.unlink()
        if move_companion:
            shutil.move(str(companion_src), str(companion_dst))

    return {
        "status": "dry_run" if dry_run else "moved",
        "src": str(src),
        "dst": str(dst),
        "target_cwd": str(local_target),
        "companion_moved": move_companion,
    }


def reprocess_jsonl_roots(
    roots: Sequence[str | Path],
    *,
    since: str | None = "7d",
    limit: int = 20,
    session_uids: Sequence[str] | None = None,
    min_age_minutes: float = DEFAULT_MIN_AGE_MINUTES,
    backup_dir: str | Path | None = None,
    deterministic_only: bool = False,
    force: bool = False,
    dry_run: bool = False,
    model: str = DEFAULT_MODEL,
    dev_root: Path | None | object = _AUTO_DEV_ROOT,
    preserve_mtime: bool = True,
    move_folders: bool = False,
    skip_active: bool = True,
    active_ids: Mapping[str, str] | None = None,
    llm_fn=None,
    log=None,
) -> dict[str, Any]:
    """Reprocess `.jsonl` session files across `roots` (backs up originals, skips active sessions, rewrites atomically)."""
    known_folders = discover_known_folders(dev_root)
    effective_since = None if session_uids else since
    explicit_files = {_real_norm(Path(r)) for r in roots if Path(r).is_file()}
    resolved_active = (
        dict(active_ids)
        if active_ids is not None
        else (discover_active_session_ids() if skip_active else {})
    )
    # Scan all matching candidates so active or already-reprocessed files do not consume `limit`.
    candidates = discover_jsonl_files(
        roots,
        since=effective_since,
        session_uids=session_uids,
        min_age_minutes=0.0,
        limit=None,
    )

    totals: Counter[str] = Counter()
    processed = 0
    skipped = 0
    skipped_active_items: list[dict[str, str]] = []
    removed_junk_total = 0
    normalized = 0
    relocated = 0
    moved = 0
    errors: list[str] = []
    details: list[dict[str, Any]] = []

    max_files = max(0, int(limit))
    for fp in candidates:
        if processed >= max_files:
            break
        eff_age = 0.0 if (session_uids or _real_norm(fp) in explicit_files) else min_age_minutes
        try:
            res = reprocess_jsonl_file(
                fp,
                backup_dir=backup_dir,
                known_folders=known_folders,
                dev_root=dev_root,
                deterministic_only=deterministic_only,
                force=force,
                dry_run=dry_run,
                model=model,
                preserve_mtime=preserve_mtime,
                skip_active=skip_active,
                active_ids=resolved_active,
                min_age_minutes=eff_age,
                llm_fn=llm_fn,
            )
        except Exception as exc:
            errors.append(f"{fp.name}: {exc}")
            if log:
                log(f"ERROR {fp.name}: {exc}")
            continue

        if res["status"] == "skipped_active":
            skipped += 1
            why = str(res.get("active_reason") or "active")
            uid_val = str(res.get("uid") or fp.stem)
            skipped_active_items.append({"path": str(fp), "uid": uid_val, "reason": why})
            if log:
                log(f"SKIP [active] {uid_val[:8]}  {fp.name} ({why})")
            continue

        if res["status"] != "ok":
            skipped += 1
            continue

        processed += 1
        srepro = res["session_repro"]
        totals.update(res["counts"])
        removed_junk_total += int(res["removed_junk"])
        if srepro["folder_status"] == "relocated":
            relocated += 1
        elif srepro["folder_status"] == "normalized":
            normalized += 1

        move_info = None
        if (
            move_folders
            and srepro["harness"] == "cc"
            and srepro["folder_status"] == "relocated"
            and srepro["folder_confidence"] == "high"
        ):
            try:
                move_info = relocate_claude_session_file(
                    fp,
                    srepro["resolved_folder"],
                    dev_root=dev_root,
                    dry_run=dry_run,
                    preserve_mtime=preserve_mtime,
                    skip_active=skip_active,
                    active_ids=resolved_active,
                )
                if move_info["status"] in ("moved", "dry_run"):
                    moved += 1
            except Exception as exc:
                errors.append(f"move {fp.name}: {exc}")

        item = {
            "path": move_info["dst"] if (move_info and move_info["status"] == "moved") else str(fp),
            "harness": srepro["harness"],
            "uid": srepro["uid"],
            "title": srepro["title"],
            "raw_cwd": srepro["raw_cwd"],
            "canonical_folder": srepro["canonical_folder"],
            "resolved_folder": srepro["resolved_folder"],
            "folder_status": srepro["folder_status"],
            "folder_reason": srepro["folder_reason"],
            "counts": res["counts"],
            "removed_junk": res["removed_junk"],
            "backup_path": res["backup_path"],
            "moved": move_info,
            "messages": res["messages"],
        }
        details.append(item)
        if log:
            fnote = (
                f"  folder: {srepro['raw_cwd'] or '-'} -> {srepro['resolved_folder']} [{srepro['folder_status']}]"
                if srepro["folder_status"] != "ok"
                else f"  folder: {srepro['resolved_folder']}"
            )
            jnote = f"  -junk:{res['removed_junk']}" if res["removed_junk"] else ""
            log(f"[{srepro['harness']}] {str(srepro['uid'])[:8]}  {res['counts']}{jnote}{fnote}")

    return {
        "files_scanned": len(candidates),
        "files_processed": processed,
        "files_skipped": skipped,
        "files_skipped_active": len(skipped_active_items),
        "skipped_active": skipped_active_items,
        "active_session_ids": dict(sorted(resolved_active.items())),
        "removed_junk": removed_junk_total,
        "folders_normalized": normalized,
        "folders_relocated": relocated,
        "files_moved": moved,
        "category_counts": dict(totals),
        "dry_run": dry_run,
        "deterministic_only": deterministic_only,
        "errors": errors,
        "details": details,
    }


def extract_jsonl_messages(
    path: str | Path,
    *,
    categories: Sequence[str] = ("spec",),
    search: str | None = None,
    repro_meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Extract categorized reprocessed messages from one `.jsonl` session file."""
    fp = Path(path)
    srepro = dict(repro_meta) if repro_meta is not None else read_jsonl_repro_meta(fp)
    if not srepro:
        return []
    cats = {normalize_category(c) for c in categories} if categories else {"spec"}
    counts = srepro.get("counts") or {}
    if srepro.get("user_messages") == 0 and srepro.get("mode") != "override":
        return []
    if counts and not any(int(counts.get(c) or 0) > 0 for c in cats):
        return []

    lines, _ = SessionHandler.read_lines(fp)
    harness = str(srepro.get("harness") or "")
    uid = str(srepro.get("uid") or fp.stem)
    q = search.strip().casefold() if search else ""
    out: list[dict[str, Any]] = []

    for line_no, rec in enumerate(lines, 1):
        if rec.get("type") == REPRO_RECORD_TYPE:
            continue
        if harness == "gemini" and isinstance(changed := rec.get("$set"), Mapping) and isinstance(changed.get("messages"), list):
            for entry in changed["messages"]:
                if not isinstance(entry, Mapping):
                    continue
                mrepro = entry.get("repro")
                if not isinstance(mrepro, Mapping):
                    continue
                cat = str(mrepro.get("category") or "")
                if cat not in cats:
                    continue
                text = _extract_text_from_content(entry.get("content"))
                if q and q not in text.casefold():
                    continue
                out.append({
                    "path": str(fp),
                    "harness": harness,
                    "uid": uid,
                    "session_title": str(srepro.get("title") or uid),
                    "raw_cwd": str(srepro.get("raw_cwd") or ""),
                    "canonical_folder": str(srepro.get("canonical_folder") or ""),
                    "resolved_folder": str(srepro.get("resolved_folder") or srepro.get("canonical_folder") or ""),
                    "folder_status": str(srepro.get("folder_status") or ""),
                    "ts": valid_session_time(entry.get("timestamp")),
                    "line": line_no,
                    "category": cat,
                    "clean_text": text,
                    "changed": bool(mrepro.get("changed")),
                })
            continue

        mrepro = rec.get("repro")
        if not isinstance(mrepro, Mapping):
            continue
        cat = str(mrepro.get("category") or "")
        if cat not in cats:
            continue
        text = extract_user_text(rec, harness=harness)
        if q and q not in text.casefold():
            continue
        out.append({
            "path": str(fp),
            "harness": harness,
            "uid": uid,
            "session_title": str(srepro.get("title") or uid),
            "raw_cwd": str(srepro.get("raw_cwd") or ""),
            "canonical_folder": str(srepro.get("canonical_folder") or ""),
            "resolved_folder": str(srepro.get("resolved_folder") or srepro.get("canonical_folder") or ""),
            "folder_status": str(srepro.get("folder_status") or ""),
            "ts": _record_timestamp(rec),
            "line": line_no,
            "category": cat,
            "clean_text": text,
            "changed": bool(mrepro.get("changed")),
        })
    return out


def query_jsonl_messages(
    roots: Sequence[str | Path],
    *,
    categories: Sequence[str] = ("spec",),
    folder: str | None = None,
    session_uid: str | None = None,
    session_uids: Sequence[str] | None = None,
    since: str | None = None,
    search: str | None = None,
    limit: int = 500,
    cache_path: str | Path | None | object = _AUTO_REPRO_CACHE,
) -> list[dict[str, Any]]:
    """Query categorized messages across reprocessed `.jsonl` files (defaults to `spec`), using the stat-keyed cache."""
    cats = tuple(dict.fromkeys(normalize_category(c) for c in categories)) if categories else ("spec",)
    cat_set = set(cats)
    max_rows = max(0, int(limit))
    if max_rows == 0:
        return []
    folder_q = folder.strip().casefold() if folder else ""
    search_q = search.strip().casefold() if search else ""
    uid_list = list(session_uids or ())
    if session_uid:
        uid_list.append(session_uid)
    files = discover_jsonl_files(
        roots,
        since=since,
        session_uids=uid_list or None,
        min_age_minutes=0.0,
    )

    resolved_cache = _resolve_repro_cache_path(cache_path)

    def _run(cache: ReproIndexCache | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for fp in files:
            srepro = cache.get_meta(fp) if cache is not None else read_jsonl_repro_meta(fp)
            if not srepro:
                continue
            if folder_q:
                resolved = str(srepro.get("resolved_folder") or srepro.get("canonical_folder") or srepro.get("raw_cwd") or "")
                if folder_q not in resolved.casefold():
                    continue
            counts = srepro.get("counts") or {}
            if srepro.get("user_messages") == 0 and srepro.get("mode") != "override":
                continue
            if counts and not any(int(counts.get(c) or 0) > 0 for c in cat_set):
                continue
            if cache is not None:
                all_rows = cache.get_messages(fp, repro_meta=srepro)
                rows = [
                    r
                    for r in all_rows
                    if r.get("category") in cat_set
                    and (not search_q or search_q in str(r.get("clean_text") or "").casefold())
                ]
            else:
                rows = extract_jsonl_messages(fp, categories=cats, search=search, repro_meta=srepro)
            out.extend(rows)
            if len(out) >= max_rows:
                return out[:max_rows]
        return out

    if resolved_cache is not None:
        with ReproIndexCache(resolved_cache) as cache:
            return _run(cache)
    return _run(None)


def query_jsonl_folder_report(
    roots: Sequence[str | Path],
    *,
    relocated_only: bool = False,
    folder: str | None = None,
    session_uids: Sequence[str] | None = None,
    since: str | None = None,
    limit: int = 500,
    cache_path: str | Path | None | object = _AUTO_REPRO_CACHE,
) -> dict[str, Any]:
    """Build consolidated working-folder & relocated-session report from reprocessed `.jsonl` files (cached)."""
    max_rows = max(0, int(limit))
    if max_rows == 0:
        return {"sessions": [], "folders": []}
    folder_q = folder.strip().casefold() if folder else ""
    files = discover_jsonl_files(roots, since=since, session_uids=session_uids, min_age_minutes=0.0)
    resolved_cache = _resolve_repro_cache_path(cache_path)

    def _run(cache: ReproIndexCache | None) -> dict[str, Any]:
        sessions_out: list[dict[str, Any]] = []
        by_folder: dict[str, dict[str, Any]] = {}
        for fp in files:
            srepro = cache.get_meta(fp) if cache is not None else read_jsonl_repro_meta(fp)
            if not srepro:
                continue
            status = str(srepro.get("folder_status") or "ok")
            if relocated_only and status != "relocated":
                continue
            resolved = str(srepro.get("resolved_folder") or srepro.get("canonical_folder") or srepro.get("raw_cwd") or "-")
            if folder_q and folder_q not in resolved.casefold():
                continue
            raw = str(srepro.get("raw_cwd") or "")
            mtime_dt = datetime.fromtimestamp(fp.stat().st_mtime, tz=UTC)
            sessions_out.append({
                "path": str(fp),
                "harness": str(srepro.get("harness") or ""),
                "uid": str(srepro.get("uid") or fp.stem),
                "title": str(srepro.get("title") or fp.stem),
                "mtime": mtime_dt,
                "raw_cwd": raw,
                "canonical_folder": str(srepro.get("canonical_folder") or ""),
                "resolved_folder": resolved,
                "folder_status": status,
                "folder_reason": str(srepro.get("folder_reason") or ""),
                "folder_confidence": str(srepro.get("folder_confidence") or ""),
                "counts": dict(srepro.get("counts") or {}),
                "unclassified": int(srepro.get("unclassified") or 0),
                "removed_junk": int(srepro.get("removed_junk") or 0),
            })
            if resolved not in by_folder:
                by_folder[resolved] = {"folder": resolved, "sessions": 0, "relocated_in": 0, "raw_variants": set()}
            bucket = by_folder[resolved]
            bucket["sessions"] += 1
            if status == "relocated":
                bucket["relocated_in"] += 1
            if raw:
                bucket["raw_variants"].add(raw)
            if len(sessions_out) >= max_rows:
                break

        summary = sorted(
            (
                {
                    "folder": b["folder"],
                    "sessions": b["sessions"],
                    "relocated_in": b["relocated_in"],
                    "raw_variants": sorted(b["raw_variants"]),
                }
                for b in by_folder.values()
            ),
            key=lambda x: (-x["sessions"], x["folder"].casefold()),
        )
        return {"sessions": sessions_out, "folders": summary}

    if resolved_cache is not None:
        with ReproIndexCache(resolved_cache) as cache:
            return _run(cache)
    return _run(None)


def set_jsonl_folder_override(
    path: str | Path,
    new_folder: str,
    *,
    reason: str = "manual override",
    preserve_mtime: bool = True,
    skip_active: bool = True,
    active_ids: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Persist an explicit manual working-folder override into the `.jsonl`'s `session-repro` record."""
    fp = Path(path)
    orig_stat = fp.stat()
    if skip_active:
        active_why = is_session_file_active(fp, active_ids=active_ids)
        if active_why:
            raise RuntimeError(f"refusing to modify active session {fp}: {active_why}")
    lines, _ = SessionHandler.read_lines(fp)
    if not lines:
        raise ValueError(f"{fp}: session file is empty")
    harness = normalize_harness(SessionHandler._harness(tuple(lines[:SNIFF]))) or ""
    was_paginated_cx = _is_paginated_codex_stream(lines, harness)
    backup_hashes = _backup_repro_provenance(lines, path=fp)
    source_hash, source_hashes = _collect_repro_provenance(lines, extra_source_hashes=backup_hashes)
    existing_repro: dict[str, Any] = {}
    kept: list[dict[str, Any]] = []
    for rec in lines:
        if rec.get("type") == REPRO_RECORD_TYPE and isinstance(rec.get("repro"), Mapping):
            existing_repro = dict(rec["repro"])
        else:
            kept.append(rec)

    if not existing_repro:
        meta = _session_metadata_from_records(kept, harness, fp)
        finfo = canonicalize_folder(meta["cwd"])
        existing_repro = {
            "version": REPRO_VERSION,
            "mode": "override",
            "harness": harness,
            "uid": meta["uid"],
            "title": meta["title"],
            "raw_cwd": meta["cwd"],
            "decoded_path": finfo["decoded_path"],
            "canonical_folder": finfo["canonical_folder"],
            "is_catchall": finfo["is_catchall"],
            "counts": {},
            "removed_junk": 0,
        }

    existing_repro.update({
        "resolved_folder": new_folder.strip(),
        "folder_status": "override",
        "folder_reason": reason,
        "folder_confidence": "high",
        "source_hash": source_hash,
        "source_hashes": source_hashes,
        "override_at": datetime.now(UTC).isoformat(timespec="seconds"),
    })
    kept.append({"type": REPRO_RECORD_TYPE, "repro": existing_repro})
    if was_paginated_cx:
        for ordinal, rec in enumerate(kept):
            rec["ordinal"] = ordinal
    if skip_active:
        cur_stat = fp.stat()
        if (cur_stat.st_mtime_ns, cur_stat.st_size) != (orig_stat.st_mtime_ns, orig_stat.st_size):
            raise RuntimeError(f"refusing to modify session {fp}: modified concurrently")
    write_jsonl_atomic(fp, kept, preserve_mtime=preserve_mtime)
    return existing_repro


def format_specs_markdown(rows: Sequence[Mapping[str, Any]], *, include_raw: bool = False) -> str:
    """Render reprocessed messages as clean Markdown grouped by consolidated folder & session."""
    if not rows:
        return "# Extracted Specifications\n\n(No matching messages found.)\n"

    grouped: dict[str, dict[str, list[Mapping[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        folder = r.get("resolved_folder") or r.get("canonical_folder") or "(unassigned)"
        skey = f"{str(r['uid'])[:8]} [{r['harness']}] {r.get('session_title') or r['uid']}"
        grouped[folder][skey].append(r)

    lines = ["# Extracted Specifications", ""]
    for folder in sorted(grouped, key=str.casefold):
        lines.append(f"## {folder}")
        lines.append("")
        for skey, items in grouped[folder].items():
            ordered = sorted(items, key=lambda x: (x.get("line") or 0, str(x.get("ts") or "")))
            first_ts = ordered[0].get("ts")
            date_lbl = first_ts.astimezone().strftime("%Y-%m-%d") if isinstance(first_ts, datetime) else ""
            lines.append(f"### {skey}" + (f" ({date_lbl})" if date_lbl else ""))
            for item in ordered:
                cat = item.get("category") or "spec"
                prefix = f"[{cat}] " if cat != "spec" else ""
                lines.append(f"- {prefix}{item['clean_text']}")
                if include_raw and item.get("changed") and item.get("raw_text"):
                    raw_one = " ".join(str(item["raw_text"]).split())
                    lines.append(f"  - _raw:_ {raw_one}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"
