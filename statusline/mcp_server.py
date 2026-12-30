"""Stdlib-only Linked Data MCP server (`statusline mcp`) over JSON-RPC 2.0 stdio.

Exposes Linked Data API discovery/read/write (`ld_api_*`), high-frequency domain
queries (`ld_fs_*`, `ld_text_search`, `ld_sessions_*`, `ld_photos_lookup`,
`ld_record_get`, `ld_entity_get`), and Project Manager task/session/file tools
(`pm_*`) directly against `https://api.karel.in/ld/v1` with zero external
dependencies and zero interactive OAuth prompts.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode
from urllib.request import Request, urlopen

from statusline.ld_task import CLOSED_STATES, _api_base
from statusline.task import (
    TASK_KINDS,
    TASK_OUTCOMES,
    UUID_RE,
    WORK_CODE_RE,
    WORK_STATES,
    LdError,
    agents,
    api_call,
    assignee_from_who,
    assignee_type_of,
    bind_session,
    detect_who,
    ensure_session,
    find_agent,
    is_cleared,
    is_generic,
    link_body,
    mirror_work_update,
    normalize_work_ref,
    require_session,
    resolve_session,
    session_entry,
    session_of,
    session_state,
    work,
    work_display_id,
    work_summary,
)

SERVER_NAME = "linked-data"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
TIMEOUT = 45.0
MAX_TEXT_CHARS = 60000
CATALOG_SERVICES = ("ld-api", "ld-pm", "ld-sessions", "ld-messages", "ld-fs", "ld-media", "ld-systems")
WRITE_METHODS = ("POST", "PATCH", "PUT")
ALEX_NAMES = frozenset({"alex", "alex karelin", "me"})
CALLER_KEYS = ("who", "actor", "author", "approved_by", "updated_by", "changed_by", "verified_by")
ALEX_ONLY_PATH_RE = re.compile(
    r"/(?:quick-review/decide|metadata/links|folders/named(?:/[^/]+)?|ui/controls/execute)/?"
)

SERVER_INSTRUCTIONS = (
    "Linked Data (`d26`, `https://api.karel.in/ld/v1`) is the primary indexed store for Alex's files, specs, "
    "notes, personal timeline, AI sessions, photos, Named Entities, and Project Manager tasks. "
    "Query Linked Data first via these tools (`ld_fs_search`, `ld_fs_browse`, `ld_text_search`, `ld_sessions_list`, "
    "`ld_photos_lookup`, `ld_entity_get`, `ld_api_discover`, `ld_api_get`) instead of brute-force filesystem globs "
    "(`rglob('*.md')`), `.codex/sessions/*.jsonl` scans, or ad-hoc SQL queries. "
    "Always call `pm_task_search` before `pm_task_create` so duplicate tasks are never minted, and refer to tasks "
    "by their sequential code (e.g. `AGENT-649`, `LD-651`)."
)


def _text(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def _int(description: str, *, minimum: int | None = None, maximum: int | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "integer", "description": description}
    if minimum is not None:
        schema["minimum"] = minimum
    if maximum is not None:
        schema["maximum"] = maximum
    return schema


def _bool(description: str) -> dict[str, Any]:
    return {"type": "boolean", "description": description}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "ld_api_discover",
        "description": (
            "List live endpoints across all seven Linked Data services (`ld-api`, `ld-pm`, `ld-sessions`, "
            "`ld-messages`, `ld-fs`, `ld-media`, `ld-systems`) via `GET /openapi/catalog`. Narrow by service, prefix, or q."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "enum": list(CATALOG_SERVICES), "description": "Filter to one Linked Data service."},
                "prefix": _text("Path prefix such as /pm, /fs, /sessions, /timeline, or /photos-lrc."),
                "q": _text("Keywords that must match the method, path, summary, or tags."),
                "limit": _int("Max endpoints returned (default 50, max 200).", minimum=1, maximum=200),
            },
        },
    },
    {
        "name": "ld_api_get",
        "description": "Read any Linked Data REST endpoint with GET (e.g. `/timeline/all-my-text/overview`, `/fs/specs`, `/photos-lrc/index/locations`). Discover paths via `ld_api_discover`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": _text("Path relative to /ld/v1, e.g. /pm/work or /fs/specs (leading /ld/v1 is accepted and stripped)."),
                "params": {"type": "object", "description": "Optional query parameters."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "ld_api_call",
        "description": (
            "Write to any Linked Data endpoint with POST, PATCH, or PUT (never DELETE). Refuses `byAlex`/`by_alex` "
            "impersonation and Alex-only approval paths; always records the caller under `who`. Prefer typed `pm_*` tools where available."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": list(WRITE_METHODS), "description": "HTTP method: POST, PATCH, or PUT."},
                "path": _text("Path relative to /ld/v1."),
                "body": {"type": "object", "description": "Optional JSON request body."},
                "params": {"type": "object", "description": "Optional query parameters."},
                "who": _text("Agent identity (e.g. agent/agy, agent/claude, agent/codex)."),
            },
            "required": ["method", "path"],
        },
    },
    {
        "name": "ld_fs_search",
        "description": (
            "Search indexed files, specs, markdown docs, repos, and archives across all hosts and NAS via `GET /fs/search` "
            "(or `GET /fs/specs` when `only_specs=true`). Use this BEFORE filesystem globs (`rglob('*.md')`)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": _text("Search query (filename, path segment, or keywords)."),
                "only_specs": _bool("When true, search tracked specification documents via `/fs/specs`."),
                "type": _text("Optional file type filter (e.g. markdown, folder, archive, code)."),
                "scheme": _text("Optional URI scheme filter (e.g. file, smb, m365, repo)."),
                "axis": _text("Optional Axis filter."),
                "in_archive": _bool("Optional filter for files inside archives."),
                "limit": _int("Max items (default 25, max 100).", minimum=1, maximum=100),
            },
            "required": ["q"],
        },
    },
    {
        "name": "ld_fs_browse",
        "description": "Browse indexed folders, files, specs, or archives via `GET /fs/browse` by URI, parent ID, or search query.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "uri": _text("Indexed folder/file URI (e.g. file://alex-pc/D:/Dev/CRAP or smb://s1.karel.in/Everything)."),
                "parent": _text("Parent folder node UUID."),
                "q": _text("Optional name filter within the browsed scope."),
                "only_specs": _bool("Restrict to specification documents."),
                "only_archives": _bool("Restrict to archive containers."),
                "limit": _int("Max items (default 40, max 200).", minimum=1, maximum=200),
            },
        },
    },
    {
        "name": "ld_text_search",
        "description": (
            "Search across Alex's unified personal text timeline (`GET /timeline/all-my-text/search`): Obsidian notes, "
            "AI prompts, recordings, dictations, emails, OneNote, messages, and LD notes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": _text("Keywords to search across Alex's text."),
                "medium": _text("Optional medium filter (e.g. ai_prompts, obsidian, recordings, ld_notes, email, imessage)."),
                "channel": _text("Optional channel filter."),
                "year": _int("Optional 4-digit year filter."),
                "since": _text("Optional inclusive start date/timestamp (YYYY-MM-DD or ISO-8601)."),
                "until": _text("Optional exclusive end date/timestamp (YYYY-MM-DD or ISO-8601)."),
                "limit": _int("Max items (default 20, max 100).", minimum=1, maximum=100),
            },
            "required": ["q"],
        },
    },
    {
        "name": "ld_sessions_list",
        "description": (
            "Search and list indexed Claude Code, Codex, Antigravity, OpenClaw, and Hermes sessions via `GET /sessions`. "
            "Use this instead of scanning `~/.codex/sessions/*.jsonl` or `~/.claude/projects` on disk."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": _text("Search query matching session title, prompt, cwd, or UID."),
                "harness": _text("Optional harness filter: agy, cc, cx, hermes, openclaw."),
                "host": _text("Optional short hostname filter: alex-pc, trix, seven, five, iot, alex-mac."),
                "status": _text("Optional status filter (e.g. active, archived)."),
                "limit": _int("Max sessions (default 20, max 100).", minimum=1, maximum=100),
            },
        },
    },
    {
        "name": "ld_session_get",
        "description": "Inspect one Linked Data session by LD UUID or harness session UID, optionally including recent turns.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": _text("Linked Data session UUID (2001...) or harness conversation/session UID."),
                "include_messages": _bool("Include recent session messages (default true)."),
                "messages_limit": _int("Number of recent messages when include_messages=true (default 20, max 100).", minimum=1, maximum=100),
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "ld_photos_lookup",
        "description": (
            "Query the Linked Data photo index (`/photos-lrc/index/lookup`, `/photos-lrc/media`, or `/photos-lrc/index/status`). "
            "Use this instead of raw `psycopg` SQL against the `photos` schema."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": _text("Free-text search over photo media (`/photos-lrc/media`)."),
                "path": _text("Exact photo path lookup (`/photos-lrc/index/lookup`)."),
                "path_like": _text("Path substring/pattern lookup (`/photos-lrc/index/lookup`)."),
                "sha256": _text("File SHA256 lookup (`/photos-lrc/index/lookup`)."),
                "image_sha256": _text("Image payload SHA256 lookup (`/photos-lrc/index/lookup`)."),
                "year": _int("Optional capture year filter (`/photos-lrc/media`)."),
                "camera": _text("Optional camera filter (`/photos-lrc/media`)."),
                "album": _text("Optional album filter (`/photos-lrc/media`)."),
                "person": _text("Optional person filter (`/photos-lrc/media`)."),
                "limit": _int("Max items (default 25, max 100).", minimum=1, maximum=100),
            },
        },
    },
    {
        "name": "ld_record_get",
        "description": "Fetch any Linked Data record by UUID (`GET /records/{id}`) or sequential work code (`GET /pm/work/{code}`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "record_id": _text("Linked Data UUID or sequential work code (e.g. AGENT-649, LD-651)."),
            },
            "required": ["record_id"],
        },
    },
    {
        "name": "ld_entity_get",
        "description": "Look up a canonical Named Entity (service, table, page, repo, product, person) and its linked tasks, bugs, pages, and specs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": _text("Entity name, table name, route, alias, or UUID."),
                "limit": _int("Max candidate matches (default 10, max 50).", minimum=1, maximum=50),
            },
            "required": ["query"],
        },
    },
    {
        "name": "pm_project_list",
        "description": (
            "List active Epics and Projects (default) or filtered Tasks in Linked Data Project Manager (`d26`). "
            "Returns sequential codes (`AGENT-1`, `LD-2`, etc.), paths, states, and assignees."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": _text("Universal status filter (default active; or new, all)."),
                "type": _text("Comma-separated work types (default epic,project when q/state/assignee omitted; or task)."),
                "kind": _text("Optional task kind filter."),
                "state": _text("Optional workflow state filter: active, in_progress, blocked, planned, suspended, completed."),
                "assignee": _text("Optional assignee slug filter (e.g. Alex, infra-ops, ld-dev)."),
                "q": _text("Optional search query."),
                "limit": _int("Max items (default 100, max 500).", minimum=1, maximum=500),
            },
        },
    },
    {
        "name": "pm_task_search",
        "description": (
            "Search existing tasks in Linked Data (`d26`) by keywords. ALWAYS call this before creating a new task "
            "so you link to an existing open/proposed task instead of creating a duplicate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "q": _text("Keywords describing the task, goal, or subsystem."),
                "include_proposed": _bool("Also search unapproved proposals (`status=new`); default true."),
                "limit": _int("Max matches returned (default 25, max 100).", minimum=1, maximum=100),
            },
            "required": ["q"],
        },
    },
    {
        "name": "pm_task_get",
        "description": "Fetch full details of a Task, Project, or Epic by sequential code (e.g. `AGENT-649`, `LD-651`) or UUID, including children, linked sessions, files, and entities.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": _text("Sequential work code (e.g. AGENT-649) or UUID."),
            },
            "required": ["work_id"],
        },
    },
    {
        "name": "pm_task_create",
        "description": (
            "Create an active Task under an existing active Project/Epic (AFTER verifying no match via `pm_task_search`), "
            "optionally linking the current session and updating the local statusline cache."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": _text("2-4 word goal-first task title (<=35 chars)."),
                "kind": {"type": "string", "enum": list(TASK_KINDS), "description": "Canonical task kind."},
                "parent": _text("Active Project or Epic sequential code (e.g. AGENT-1, LD-2) or UUID."),
                "session": _text("Optional current session UID or LD session UUID to bind."),
                "state": {"type": "string", "enum": list(WORK_STATES), "description": "Initial workflow state (default active)."},
                "assignee": _text("Optional explicit assignee slug."),
                "assignee_type": {"type": "string", "enum": ["agent", "human", "unassigned"]},
                "evidence": _text("Why this task was created."),
                "who": _text("Agent identity (e.g. agent/agy, agent/claude, agent/codex)."),
            },
            "required": ["title", "kind"],
        },
    },
    {
        "name": "pm_task_update",
        "description": (
            "Update workflow state, outcome, outcome_summary, waiting_on, blocker_reason, assignee, or parent on a Task "
            "(accepts sequential code or UUID) and sync local statusline cache."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": _text("Sequential work code (e.g. AGENT-649) or UUID."),
                "state": {"type": "string", "enum": list(WORK_STATES)},
                "outcome": {"type": "string", "enum": [*TASK_OUTCOMES, ""]},
                "outcome_summary": _text("Concise factual deliverable or pause summary."),
                "waiting_on": _text("Who or what the task waits on (or empty string to clear)."),
                "blocker_reason": _text("Concrete blocker description (or empty string to clear)."),
                "assignee": _text("Assignee name/slug."),
                "assignee_type": {"type": "string", "enum": ["agent", "human", "unassigned"]},
                "parent_id": _text("New parent Project/Epic sequential code or UUID."),
                "ruling": _text("Optional PM ruling: complete, block, unblock, abandon, supersede, approve, reject."),
                "session": _text("Optional session UID/UUID updating this task."),
                "evidence": _text("Verification evidence or rationale."),
                "who": _text("Agent identity (e.g. agent/agy)."),
            },
            "required": ["work_id"],
        },
    },
    {
        "name": "pm_session_link",
        "description": "Link a session (or pin a specific message UUID `2002...`) to an existing Task/Project/Epic and set it as the session's current task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": _text("Sequential work code (e.g. AGENT-649) or UUID."),
                "session": _text("Session UID or LD session UUID (required unless message_id is passed)."),
                "message_id": _text("Optional message UUID (2002...) to pin as start/end/handoff boundary."),
                "evidence": _text("Why this session or message links to the task."),
                "who": _text("Agent identity (e.g. agent/agy)."),
            },
            "required": ["work_id"],
        },
    },
    {
        "name": "pm_file_link",
        "description": "Attach a modified or referenced file path to a Linked Data Task and/or Session (`POST /pm/file-links`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": _text("Absolute or repo-relative file path."),
                "work_id": _text("Sequential work code (e.g. AGENT-649) or UUID."),
                "session": _text("Optional session UID or LD session UUID."),
                "changed": _bool("True when modified by this work (default true)."),
                "host": _text("Optional short lowercase hostname (defaults to this host)."),
                "evidence": _text("Short note describing what changed or why referenced."),
                "who": _text("Agent identity (e.g. agent/agy)."),
            },
            "required": ["path"],
        },
    },
]


def _is_alex(value: Any) -> bool:
    return re.sub(r"^human[:/]\s*", "", str(value or "").strip().lower()) in ALEX_NAMES


def reject_by_alex(value: Any, path: str = "arguments") -> None:
    """Refuse any key asserting Alex's approval (`byAlex`, `by_alex`, `alex_verified`, `verified_by='alex'`)."""
    if isinstance(value, dict):
        for key, val in value.items():
            norm = re.sub(r"[^a-z]", "", str(key).lower())
            if norm.endswith("byalex") or norm.startswith(("alexverified", "alexadmitted")):
                raise ValueError(f"{path}.{key} is refused: only Alex records his approval, never an agent")
            if norm == "verifiedby" and _is_alex(val):
                raise ValueError(f"{path}.{key} is refused: only Alex records his verification, never an agent")
            reject_by_alex(val, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, val in enumerate(value):
            reject_by_alex(val, f"{path}[{idx}]")


def agent_who(who: Any) -> str:
    raw = str(who or "").strip() or detect_who() or "agent/agy"
    if _is_alex(raw):
        raise ValueError(f"who must name the agent making this write, e.g. agent/agy (got {who!r})")
    return raw


def clean_path(path: Any) -> str:
    """Validate a path under `/ld/v1` and strip a redundant leading `/ld/v1` prefix."""
    raw = str(path or "").strip()
    decoded = unquote(raw)
    if (
        not re.fullmatch(r"/[A-Za-z0-9_./~%+,=:!-]*", raw)
        or re.search(r"[\\@?#%\x00-\x1f\x7f]|//", decoded)
        or bool({"." , ".."} & set(decoded.split("/")))
    ):
        raise ValueError(f"path must be relative to /ld/v1 without query string or traversal (got {path!r})")
    if decoded == "/ld/v1" or decoded.startswith("/ld/v1/"):
        raw = raw.removeprefix("/ld/v1") or "/"
        if raw.startswith("/ld/v1"):
            raise ValueError(f"path repeats /ld/v1 (got {path!r})")
    return raw


def _request(api: str, method: str, path: str, *, body: Any = None, params: dict[str, Any] | None = None) -> Any:
    clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    query = ("?" + urlencode(clean_params, doseq=True)) if clean_params else ""
    url = api.rstrip("/") + path + query
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, method=method, headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
            ctype = str(resp.headers.get("content-type") or "").lower()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:600]
        raise LdError(f"Linked Data HTTP {exc.code} {method} {path}: {detail}") from exc
    if not raw.strip():
        return {"ok": True}
    if "json" in ctype and "ndjson" not in ctype:
        return json.loads(raw)
    return {"content_type": ctype or "text/plain", "text": raw.decode("utf-8", errors="replace")}


def _compact_work_row(item: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {
        "code": work_display_id(item),
        "id": str(item.get("id") or ""),
        "type": str(item.get("type") or "task"),
        "path": str(item.get("path") or item.get("display_name") or item.get("title") or ""),
        "status": str(item.get("status") or "active"),
        "work_state": str(item.get("work_state") or item.get("status") or "active"),
    }
    if item.get("kind"):
        row["kind"] = item["kind"]
    if item.get("assignee"):
        row["assignee"] = item["assignee"]
    if item.get("waiting_on"):
        row["waiting_on"] = item["waiting_on"]
    if item.get("updated") or item.get("work_updated"):
        row["updated"] = item.get("updated") or item.get("work_updated")
    return row


def _call_tool(api: str, name: str, args: dict[str, Any]) -> Any:
    if name == "ld_api_discover":
        res = _request(api, "GET", "/openapi/catalog", params={
            "service": args.get("service"),
            "prefix": args.get("prefix"),
            "q": args.get("q"),
        })
        limit = max(1, min(200, int(args.get("limit") or 50)))
        if isinstance(res, dict) and isinstance(res.get("endpoints"), list):
            eps = res["endpoints"]
            return {
                "ok": res.get("ok", True),
                "services": res.get("services"),
                "total": res.get("total", len(eps)),
                "returned": min(len(eps), limit),
                "endpoints": eps[:limit],
            }
        return res

    if name == "ld_api_get":
        target = clean_path(args.get("path"))
        params = args.get("params")
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a JSON object")
        return _request(api, "GET", target, params=params)

    if name == "ld_api_call":
        verb = str(args.get("method") or "").strip().upper()
        if verb not in WRITE_METHODS:
            raise ValueError(f"ld_api_call takes {', '.join(WRITE_METHODS)}, not {args.get('method')!r}")
        target = clean_path(args.get("path"))
        if ALEX_ONLY_PATH_RE.fullmatch(unquote(target)):
            raise ValueError(f"{target} records Alex's own ruling and cannot be called by an agent")
        body = args.get("body")
        params = args.get("params")
        if body is not None and not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be a JSON object")
        payload = dict(body or {})
        reject_by_alex(payload, "body")
        reject_by_alex(params, "params")
        for source in (payload, params or {}):
            for key in CALLER_KEYS:
                if _is_alex(source.get(key)):
                    raise ValueError(f"{key} is refused: an agent cannot write as Alex")
        caller = agent_who(payload.get("who") or args.get("who"))
        if not target.startswith("/ui/"):
            payload |= {"who": caller, "by_alex": False}
        return _request(api, verb, target, body=payload, params=params)

    if name == "ld_fs_search":
        q = str(args.get("q") or "").strip()
        if not q:
            raise ValueError("q is required")
        limit = max(1, min(100, int(args.get("limit") or 25)))
        if args.get("only_specs"):
            return _request(api, "GET", "/fs/specs", params={"q": q, "limit": limit})
        params: dict[str, Any] = {"q": q, "limit": limit}
        for key in ("type", "scheme", "axis"):
            if args.get(key):
                params[key] = args[key]
        if args.get("in_archive") is not None:
            params["in_archive"] = "true" if args["in_archive"] else "false"
        return _request(api, "GET", "/fs/search", params=params)

    if name == "ld_fs_browse":
        limit = max(1, min(200, int(args.get("limit") or 40)))
        params = {"limit": limit}
        for key in ("uri", "parent", "q"):
            if args.get(key):
                params[key] = args[key]
        for bkey in ("only_specs", "only_archives"):
            if args.get(bkey):
                params[bkey] = "true"
        return _request(api, "GET", "/fs/browse", params=params)

    if name == "ld_text_search":
        q = str(args.get("q") or "").strip()
        if not q:
            raise ValueError("q is required")
        params = {"q": q, "limit": max(1, min(100, int(args.get("limit") or 20)))}
        for key in ("medium", "channel", "year", "since", "until"):
            if args.get(key) not in (None, ""):
                params[key] = args[key]
        return _request(api, "GET", "/timeline/all-my-text/search", params=params)

    if name == "ld_sessions_list":
        params = {"limit": max(1, min(100, int(args.get("limit") or 20)))}
        for key in ("q", "harness", "host", "status"):
            if args.get(key):
                params[key] = args[key]
        return _request(api, "GET", "/sessions", params=params)

    if name == "ld_session_get":
        ref = str(args.get("session_id") or "").strip()
        if not ref:
            raise ValueError("session_id is required")
        detail = resolve_session(api, ref)
        if not detail:
            raise LdError(f"Session not found: {ref}")
        sess = session_of(detail)
        out_obj: dict[str, Any] = {"session": detail}
        if args.get("include_messages", True) and sess.get("id"):
            mlimit = max(1, min(100, int(args.get("messages_limit") or 20)))
            msgs = _request(api, "GET", f"/sessions/{quote(str(sess['id']))}/messages", params={"limit": mlimit})
            out_obj["messages"] = msgs
        return out_obj

    if name == "ld_photos_lookup":
        lookup_keys = ("path", "path_like", "sha256", "image_sha256")
        media_keys = ("q", "year", "camera", "album", "person")
        limit = max(1, min(100, int(args.get("limit") or 25)))
        if any(args.get(k) not in (None, "") for k in lookup_keys):
            params = {k: args[k] for k in lookup_keys if args.get(k) not in (None, "")}
            params["limit"] = limit
            return _request(api, "GET", "/photos-lrc/index/lookup", params=params)
        if any(args.get(k) not in (None, "") for k in media_keys):
            params = {k: args[k] for k in media_keys if args.get(k) not in (None, "")}
            params["limit"] = limit
            return _request(api, "GET", "/photos-lrc/media", params=params)
        return _request(api, "GET", "/photos-lrc/index/status")

    if name == "ld_record_get":
        ref = normalize_work_ref(args.get("record_id"))
        if not ref:
            raise ValueError("record_id is required")
        if WORK_CODE_RE.fullmatch(ref):
            return _request(api, "GET", f"/pm/work/{quote(ref)}")
        return _request(api, "GET", f"/records/{quote(ref)}")

    if name == "ld_entity_get":
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        limit = max(1, min(50, int(args.get("limit") or 10)))
        if UUID_RE.match(query):
            return _request(api, "GET", f"/named-entities/{quote(query.lower())}")
        found = _request(api, "GET", "/named-entities", params={"q": query, "limit": limit})
        matches = found.get("items") or [] if isinstance(found, dict) else []
        if not matches:
            return {"query": query, "matches": [], "entity": None}
        top_id = str(matches[0]["id"])
        detail = _request(api, "GET", f"/named-entities/{quote(top_id)}")
        return {"query": query, "matches": matches, "detail": detail}

    if name == "pm_project_list":
        status = str(args.get("status") or "active").strip()
        limit = max(1, min(500, int(args.get("limit") or 100)))
        wtype = str(args.get("type") or "").strip()
        if not wtype and not any(args.get(k) for k in ("q", "state", "assignee", "kind")):
            wtype = "epic,project"
        params: dict[str, Any] = {"status": status, "limit": limit}
        if wtype:
            params["type"] = wtype
        for src_k, dst_k in (("kind", "kind"), ("state", "work_state"), ("assignee", "assignee"), ("q", "q")):
            if args.get(src_k):
                params[dst_k] = args[src_k]
        res = _request(api, "GET", "/pm/work", params=params)
        items = [_compact_work_row(it) for it in (res.get("items") or []) if isinstance(it, dict)]
        return {"total": len(items), "items": items}

    if name == "pm_task_search":
        q = str(args.get("q") or "").strip()
        if not q:
            raise ValueError("q is required")
        limit = max(1, min(100, int(args.get("limit") or 25)))
        include_proposed = args.get("include_proposed", True) is not False
        statuses = ("active", "new") if include_proposed else ("active",)
        seen: set[str] = set()
        matches: list[dict[str, Any]] = []
        for st in statuses:
            res = _request(api, "GET", "/pm/work", params={"status": st, "q": q, "limit": limit})
            for it in res.get("items") or []:
                if not isinstance(it, dict):
                    continue
                wid = str(it.get("id") or "")
                if not wid or wid in seen:
                    continue
                seen.add(wid)
                matches.append(_compact_work_row(it))
        return {"query": q, "total": len(matches), "items": matches[:limit]}

    if name == "pm_task_get":
        ref = normalize_work_ref(args.get("work_id"))
        if not ref:
            raise ValueError("work_id is required")
        return _request(api, "GET", f"/pm/work/{quote(ref)}")

    if name == "pm_task_create":
        reject_by_alex(args)
        title = str(args.get("title") or "").strip()
        kind = str(args.get("kind") or "").strip().lower()
        if not title:
            raise ValueError("title is required")
        if kind not in TASK_KINDS:
            raise ValueError(f"kind must be one of: {', '.join(TASK_KINDS)}")
        who = agent_who(args.get("who"))
        sid = suid = sharn = None
        agent = None
        if args.get("session"):
            sid, suid, sharn = ensure_session(api, str(args["session"]), who=who)
            agent = find_agent(agents(api), suid, sid)
        a_type, a_name, a_harness = assignee_from_who(who)
        explicit_assignee = args.get("assignee")
        explicit_type = args.get("assignee_type")
        if explicit_assignee:
            assignee = str(explicit_assignee).strip()
            atype = explicit_type or assignee_type_of(assignee)
        elif explicit_type == "unassigned":
            assignee, atype = None, "unassigned"
        elif agent and agent.get("slug") and is_generic(a_name):
            assignee, atype = str(agent["slug"]), explicit_type or "agent"
        else:
            assignee, atype = a_name, explicit_type or a_type
        body: dict[str, Any] = {
            "title": title,
            "type": "task",
            "kind": kind,
            "who": who,
            "work_state": str(args.get("state") or "active").strip().lower(),
            "assignee_type": atype,
            "confidence": 1.0,
        }
        if assignee is not None:
            body["assignee"] = assignee
        if atype != "human" and a_harness:
            body["assignee_harness"] = a_harness
        if args.get("parent"):
            body["parent_id"] = normalize_work_ref(args["parent"])
        if sid:
            body["session_id"] = sid
        if args.get("evidence"):
            body["evidence"] = str(args["evidence"])
        created = api_call(api, "POST", "/pm/work", body)
        node = created.get("work") if isinstance(created.get("work"), dict) else created
        wid = str(node.get("id") or created.get("id") or "")
        if sid and suid and wid:
            full = work(api, wid) or node
            state = str(full.get("work_state") or body["work_state"]).lower()
            current = None if is_cleared(state) else work_summary(full, work_id=wid, title=title, work_state=state, kind=kind)
            if current is not None:
                api_call(api, "PATCH", f"/pm/sessions/{sid}/current-work", {"work_id": current["id"], "who": who})
            bind_session(suid, sid, sharn, current, session_state(api, sid)["tasks"])
        return created

    if name == "pm_task_update":
        reject_by_alex(args)
        ref = normalize_work_ref(args.get("work_id"))
        if not ref:
            raise ValueError("work_id is required")
        who = agent_who(args.get("who"))
        sid = suid = sharn = None
        if args.get("session"):
            sid, suid, sharn = ensure_session(api, str(args["session"]), who=who)
        body = {"who": who, "confidence": 1.0}
        for src_k, dst_k in (
            ("state", "work_state"),
            ("outcome", "outcome"),
            ("outcome_summary", "outcome_summary"),
            ("waiting_on", "waiting_on"),
            ("blocker_reason", "blocker_reason"),
            ("assignee", "assignee"),
            ("assignee_type", "assignee_type"),
            ("ruling", "ruling"),
            ("evidence", "evidence"),
        ):
            if args.get(src_k) is not None:
                body[dst_k] = args[src_k]
        if args.get("parent_id") is not None:
            body["parent_id"] = normalize_work_ref(args["parent_id"]) or None
        if sid:
            body["session_id"] = sid
        res = api_call(api, "PATCH", f"/pm/work/{quote(ref)}", body)
        node = res.get("work") if isinstance(res, dict) and isinstance(res.get("work"), dict) else (res if isinstance(res, dict) else {})
        canonical_id = str(node.get("id") or res.get("id") or ref).strip()
        state = str(node.get("work_state") or body.get("work_state") or "").lower()
        cleared = is_cleared(state, args.get("ruling"))
        if suid and sid:
            bind_session(suid, sid, sharn, None if cleared else work_summary(node, work_id=canonical_id, work_state=state))
        else:
            mirror_work_update(canonical_id, node, cleared=cleared)
        return res

    if name == "pm_session_link":
        reject_by_alex(args)
        ref = normalize_work_ref(args.get("work_id"))
        if not ref:
            raise ValueError("work_id is required")
        who = agent_who(args.get("who"))
        evidence = str(args.get("evidence") or "")
        if args.get("message_id"):
            return api_call(api, "POST", "/pm/links", link_body(who, str(args["message_id"]).strip(), ref, evidence))
        if not args.get("session"):
            raise ValueError("Pass session or message_id")
        sid, suid, sharn = ensure_session(api, str(args["session"]), who=who)
        res = api_call(api, "POST", "/pm/links", link_body(who, sid, ref, evidence or f"Linked live session {suid}"))
        node = work(api, ref)
        canonical_id = str(node.get("id") or ref).strip()
        state = str(node.get("work_state") or "active").lower()
        current = None if is_cleared(state) else work_summary(node, work_id=canonical_id, work_state=state)
        if current is not None:
            api_call(api, "PATCH", f"/pm/sessions/{sid}/current-work", {"work_id": current["id"], "who": who})
        cached = session_entry(suid)
        bind_session(suid, sid, sharn, current, session_state(api, sid)["tasks"], cwd=cached.get("cwd"))
        return res

    if name == "pm_file_link":
        reject_by_alex(args)
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            raise ValueError("path is required")
        who = agent_who(args.get("who"))
        host = str(args.get("host") or platform.node().split(".")[0]).strip().lower()
        sid = require_session(api, str(args["session"])) if args.get("session") else None
        resolved = str(Path(raw_path).resolve()) if Path(raw_path).exists() else raw_path
        body: dict[str, Any] = {
            "who": who,
            "path": resolved,
            "host": host,
            "changed": args.get("changed", True) is not False,
        }
        if args.get("work_id"):
            body["work_id"] = normalize_work_ref(args["work_id"])
        if sid:
            body["session_id"] = sid
        if args.get("evidence"):
            body["evidence"] = str(args["evidence"])
        return api_call(api, "POST", "/pm/file-links", body)

    raise ValueError(f"Unknown tool: {name}")


def _format_tool_result(result: Any) -> str:
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + f"\n... [truncated {len(text) - MAX_TEXT_CHARS} chars; pass tighter filters or limit]"


def mcp_respond(method: str, params: dict[str, Any], *, api: str) -> dict[str, Any]:
    if method == "initialize":
        proto = str(params.get("protocolVersion") or "").strip() or DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": proto,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": SERVER_INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        tname = str(params.get("name") or "").strip()
        targs = params.get("arguments")
        if targs is None:
            targs = {}
        if not isinstance(targs, dict):
            return {"content": [{"type": "text", "text": "Tool arguments must be a JSON object"}], "isError": True}
        try:
            result = _call_tool(api, tname, targs)
            return {"content": [{"type": "text", "text": _format_tool_result(result)}], "isError": False}
        except Exception as exc:
            return {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}
    if method == "resources/list":
        return {"resources": []}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "prompts/list":
        return {"prompts": []}
    raise KeyError(method)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="statusline mcp",
        description="Stdio JSON-RPC 2.0 MCP server for Linked Data API, search, sessions, photos, and Project Manager.",
    )
    ap.add_argument("--api", help="Linked Data API base URL (default: LD_API, else gppu configuration)")
    ap.add_argument("--state-dir", help="Directory of task_state.json (default: LD_TASK_STATE_DIR, else user cache)")
    return ap


def run_ld_mcp(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv or [])
    if args.state_dir:
        os.environ["LD_TASK_STATE_DIR"] = args.state_dir
    api = (args.api or _api_base() or "").rstrip("/")
    if not api:
        print("statusline mcp: no Linked Data API configured (set LD_API or pass --api)", file=sys.stderr)
        sys.exit(1)

    for raw_line in sys.stdin.buffer:
        if not raw_line.strip():
            continue
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(raw_line.decode("utf-8"))
            if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue  # JSON-RPC notification (e.g. notifications/initialized)
            else:
                reply["id"] = request["id"]
                reply["result"] = mcp_respond(request["method"], request.get("params") or {}, api=api)
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError) as exc:
            reply["error"] = {"code": -32602, "message": f"Invalid parameters: {exc}"}
        sys.stdout.buffer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
