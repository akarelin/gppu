"""`statusline task`: Linked Data tasks, session links and file links (`/pm/*`), drop-in for `ld-task.py`.

Every write that moves a session's current task also updates `task_state.json`, the cache the hook writes and the status
line reads (`statusline/ld_task.py`). Zero arguments print active Epics/Projects and open tasks. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sys
import time
from datetime import datetime, timezone
from glob import escape
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from statusline.ld_task import CLOSED_STATES, _EXCLUDED_LINK_STATUSES, _api_base, _state_file

TIMEOUT = 30.0
AGENTS_TTL = 300.0
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
WORK_CODE_RE = re.compile(r"^[A-Za-z]{2,5}-[1-9][0-9]*$")
SESSION_PREFIX_RE = re.compile(
    r"^(agy|antigravity|cc|claude|claude-code|cx|codex|hermes|openclaw):(\S{8,})$",
    re.I,
)
GENERIC_ASSIGNEES = frozenset({
    "", "unassigned", "agent", "cli", "agy", "antigravity", "cc", "claude", "claude code", "claude-code", "cx", "codex",
    "hermes", "openclaw",
})
HUMANS = frozenset({"alex", "alex karelin", "me"})
TASK_KINDS = ("feature", "problem", "breakfix", "chore", "experiment", "plan", "idea", "question", "ongoing")
TASK_OUTCOMES = ("closed", "paused", "abandoned")
WORK_STATES = ("planned", "active", "in_progress", "blocked", "suspended", "completed", "abandoned", "superseded")
CLEAR_STATES = CLOSED_STATES | {"suspended", "paused"}
CLEAR_RULINGS = frozenset({"complete", "abandon", "supersede", "archive", "reject"})
RULING_STATES = {"complete": "completed", "abandon": "abandoned", "block": "blocked", "supersede": "superseded"}
HARNESS_DEFAULTS: dict[str, tuple[str, str]] = {
    "agy": ("Antigravity", "agy"),
    "antigravity": ("Antigravity", "agy"),
    "claude": ("Claude Code", "cc"),
    "claude-code": ("Claude Code", "cc"),
    "cc": ("Claude Code", "cc"),
    "codex": ("Codex", "cx"),
    "cx": ("Codex", "cx"),
    "hermes": ("Hermes", "hermes"),
    "openclaw": ("OpenClaw", "openclaw"),
}


class LdError(RuntimeError):
    pass


# region - task_state.json and the agents cache, shared with the hook and the status line
def load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise LdError(f"{path}: not a JSON object")
    return data


def normalize_work_ref(ref: str | None) -> str:
    """Normalize a work reference: uppercase sequential codes (`agent-101` -> `AGENT-101`, `ld-17` -> `LD-17`, `cv-12` -> `CV-12`), trim UUIDs cleanly."""
    raw = str(ref or "").strip()
    if WORK_CODE_RE.fullmatch(raw):
        return raw.upper()
    return raw


def work_display_id(item: dict[str, Any], *, id_key: str = "id") -> str:
    """Prefer the human-readable sequential code (`AGENT-101`, `LD-17`, `CV-12`) when present, else the raw work ID."""
    code = str(item.get("code") or item.get("work_code") or "").strip().upper()
    if code:
        return code
    return str(item.get(id_key) or item.get("id") or item.get("work_id") or "")


def normalize_session_ref(ref: str, harness: str | None = None) -> tuple[str, str | None]:
    """Strip a leading harness prefix (`agy:<uid>`, `cc:<uid>`, `cx:<uid>`) so prefixed refs never spawn duplicate sessions."""
    raw = str(ref or "").strip()
    if m := SESSION_PREFIX_RE.match(raw):
        prefix, inner = m.group(1).lower(), m.group(2).strip()
        inferred = HARNESS_DEFAULTS.get(prefix, (prefix, prefix))[1]
        return inner, harness or inferred
    return raw, harness


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:  # .. Windows: a reader holds the file open for a moment
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def session_entry(session_uid: str) -> dict[str, Any]:
    uid, _ = normalize_session_ref(session_uid)
    sessions = load_json(_state_file()).get("sessions") or {}
    entry = sessions.get(uid) or sessions.get(session_uid)
    return dict(entry) if isinstance(entry, dict) else {}


def update_session(session_uid: str, patch: dict[str, Any]) -> dict[str, Any]:
    uid, _ = normalize_session_ref(session_uid)
    path = _state_file()
    state = load_json(path)
    sessions = state.setdefault("sessions", {})
    entry = {**(sessions.get(uid) or {}), **patch, "updated_at": now_iso()}
    sessions[uid] = entry
    write_json(path, state)
    return entry


def bind_session(session_uid: str, sid: str, harness: str | None, current: dict[str, Any] | None,
                 tasks: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    """The session's explicit current task in the cache: `current` or none, as d26 now has it."""
    now = time.time()
    patch: dict[str, Any] = {
        "session_id": sid,
        "harness": harness,
        "ignored": False,
        "active_work_id": current["id"] if current else None,
        "active_work_ids": [current["id"]] if current else [],
        "current_work": current,
        "current_work_updated_at": now,
        "last_checked_at": now,
        **extra,
    }
    if tasks is not None:
        patch["tasks"] = tasks
    return update_session(session_uid, patch)


def mirror_work_update(work_id: str, work_node: dict[str, Any], *, cleared: bool) -> None:
    """A task updated without a session: every cached session whose current task it is follows it."""
    path = _state_file()
    state = load_json(path)
    sessions = state.get("sessions") or {}
    current = None if cleared else work_summary(work_node, work_id=work_id)
    changed = False
    for entry in sessions.values():
        cw_id = str((entry.get("current_work") or {}).get("id") or "")
        if work_id not in (str(entry.get("active_work_id") or ""), cw_id):
            continue
        entry["active_work_id"] = None if cleared else work_id
        entry["current_work"] = current
        entry["active_work_ids"] = [i for i in entry.get("active_work_ids") or [] if str(i) != work_id] if cleared else [work_id]
        entry["current_work_updated_at"] = time.time()
        entry["updated_at"] = now_iso()
        changed = True
    if changed:
        write_json(path, state)
# endregion


# region - Linked Data API
def api_call(api: str, method: str, path: str, body: Any = None, *, timeout: float = TIMEOUT) -> Any:
    url = api.rstrip("/") + path
    data = body if body is None or isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    req = Request(url, data=data, method=method, headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except HTTPError as exc:
        raise LdError(f"HTTP {exc.code} {method} {url}: {exc.read().decode('utf-8', errors='replace')[:500]}") from exc
    return json.loads(raw) if raw.strip() else {}


def work(api: str, work_id: str) -> dict[str, Any]:
    w = api_call(api, "GET", f"/pm/work/{quote(work_id)}").get("work")
    return w if isinstance(w, dict) else {}


def work_summary(src: Any, *, work_id: str = "", title: str = "", work_state: str = "", kind: str | None = None) -> dict[str, Any] | None:
    """A task as `current_work` in `task_state.json`, from a work node, a session's work item, or a cached task."""
    src = src if isinstance(src, dict) else {}
    wid = str(src.get("id") or src.get("work_id") or work_id or "").strip()
    if not wid:
        return None
    w_title = str(src.get("display_name") or src.get("title") or src.get("work_title") or title or wid).strip()
    w_path = str(src.get("path") or src.get("work_path") or w_title).strip()
    w_code = str(src.get("code") or src.get("work_code") or "").strip().upper() or None
    out_summary: dict[str, Any] = {
        "id": wid,
        "title": w_title,
        "path": w_path,
        "work_path": w_path,
        "work_state": str(src.get("work_state") or work_state or "active").strip().lower(),
        "kind": str(src.get("kind") or src.get("work_kind") or kind or "").strip().lower(),
        "link_status": str(src.get("link_status") or "active").strip().lower(),
        "work_updated": src.get("work_updated") or src.get("updated") or "",
        "assignee": str(src.get("assignee") or "").strip(),
        "assignee_type": str(src.get("assignee_type") or "").strip().lower(),
        "waiting_on": str(src.get("waiting_on") or "").strip(),
        "blocker_reason": str(src.get("blocker_reason") or "").strip(),
    }
    if w_code:
        out_summary["code"] = w_code
    return out_summary


def session_state(api: str, sid: str) -> dict[str, Any]:
    """A session's linked tasks and its explicit current task, as d26 has them (`GET /pm/sessions/{sid}/files`)."""
    files = api_call(api, "GET", f"/pm/sessions/{quote(sid)}/files")
    tasks = [
        {
            "id": str(w["work_id"]),
            **({"code": str(w.get("work_code") or w.get("code")).strip().upper()} if (w.get("work_code") or w.get("code")) else {}),
            "title": w.get("work_title") or str(w["work_id"]),
            "path": w.get("work_path") or w.get("work_title") or str(w["work_id"]),
            "work_state": str(w.get("work_state") or "").lower(),
            "kind": w.get("work_kind") or "",
            "link_id": w.get("link_id"),
            "link_status": w.get("link_status") or "active",
            "link_created": w.get("link_created"),
            "link_updated": w.get("link_updated"),
            "work_updated": w.get("work_updated"),
            "assignee": w.get("assignee") or "",
            "assignee_type": w.get("assignee_type") or "",
            "waiting_on": w.get("waiting_on") or "",
            "blocker_reason": w.get("blocker_reason") or "",
        }
        for w in files.get("work_items") or []
        if w.get("work_id") and str(w.get("link_status") or "active").lower() not in _EXCLUDED_LINK_STATUSES
    ]
    current = work_summary(files.get("current_work"))
    current_id = str(files.get("current_work_id") or (current or {}).get("id") or "").strip() or None
    if current_id and current is None:
        current = work_summary(next((t for t in tasks if t["id"] == current_id), None) or work(api, current_id))
    sess = files.get("session") if isinstance(files.get("session"), dict) else {}
    return {
        "files": files,
        "session_id": str(sess.get("id") or sid),  # .. the row d26 answered for, when `sid` was merged into another
        "tasks": tasks,
        "has_current_work": "current_work_id" in files or "current_work" in files,
        "current_work_id": current_id,
        "current_work": current,
        "current_work_updated_at": files.get("current_work_updated_at") or sess.get("current_work_updated_at"),
    }


def _strings(val: Any) -> list[str]:
    if isinstance(val, str):
        return [val.strip()] if val.strip() else []
    if isinstance(val, (list, tuple, set)):
        return [str(v).strip() for v in val if str(v or "").strip()]
    return []


def compact_agent(it: dict[str, Any]) -> dict[str, Any]:
    ids: list[str] = []
    uids: list[str] = []
    linked = [it.get("canonical_session"), it.get("active_session")]
    for key in ("sessions", "linked_sessions"):
        if isinstance(it.get(key), list):
            linked += it[key]
    for obj in linked:
        if isinstance(obj, str) and obj.strip():
            uids.append(obj.strip())
        elif isinstance(obj, dict) and str(obj.get("status") or "active").lower() not in _EXCLUDED_LINK_STATUSES:
            ids += _strings([obj.get("id"), obj.get("session_id")])
            uids += _strings([obj.get("uid"), obj.get("session_uid")])
    contact = it.get("contact_endpoint") if isinstance(it.get("contact_endpoint"), dict) else {}
    scope = it.get("declared_scope") if isinstance(it.get("declared_scope"), dict) else {}
    out = {
        key: str(it.get(key) or "").strip()
        for key in ("id", "slug", "role", "domain", "description", "host", "cwd", "prompt_path")
    }
    out.update({
        "display_name": str(it.get("display_name") or it.get("title") or it.get("slug") or "").strip(),
        "kind": str(it.get("kind") or "").strip().lower(),
        "harness": str(it.get("harness") or "").strip().lower(),
        "status": str(it.get("status") or "active").strip().lower(),
        "enabled": it.get("enabled", True) is not False,
        "delegate": it.get("delegate") or it.get("delegate_agent") or it.get("dev_agent") or it.get("subagent_slug") or contact.get("delegate"),
        "delegates": _strings(it.get("delegates") or contact.get("delegates")),
        "can_edit_code": scope["can_edit_code"] if "can_edit_code" in scope else it.get("can_edit_code"),
        "session_uids": list(dict.fromkeys(_strings(it.get("session_uids")))),
        "linked_session_ids": list(dict.fromkeys(ids + _strings(it.get("linked_session_ids")))),
        "linked_session_uids": list(dict.fromkeys(uids + _strings(it.get("linked_session_uids")))),
    })
    for key in ("canonical_session_id", "canonical_session_uid", "active_session_id", "active_session_uid"):
        out[key] = str(it.get(key) or "").strip() or None
    return out


def agents(api: str, *, timeout: float = 6.0) -> list[dict[str, Any]]:
    """Registered persistent agents (`GET /agents`), cached for AGENTS_TTL seconds beside `task_state.json`."""
    path = _state_file().parent / "agents_cache.json"
    cached = load_json(path)
    if isinstance(cached.get("items"), list) and time.time() - float(cached.get("fetched_at") or 0) < AGENTS_TTL:
        return cached["items"]
    data = api_call(api, "GET", "/agents", timeout=timeout)
    raw = data.get("items") if isinstance(data, dict) else data
    items = [compact_agent(it) for it in raw or [] if isinstance(it, dict) and it.get("slug")]
    write_json(path, {"fetched_at": time.time(), "items": items})
    return items


def find_agent(items: list[dict[str, Any]], *refs: str | None) -> dict[str, Any] | None:
    """The persistent agent whose active or canonical session is one of `refs`, else one that lists it among its sessions."""
    targets = {str(r).strip().lower() for r in refs if r and str(r).strip()}
    if not targets:
        return None
    secondary = None
    for agent in items:
        if not agent.get("slug") or agent.get("enabled") is False:
            continue
        if agent.get("status") in ("archived", "retired", "deleted", "rejected"):
            continue
        keys = ("active_session_uid", "canonical_session_uid", "active_session_id", "canonical_session_id")
        if targets & {str(agent[k]).lower() for k in keys if agent.get(k)}:
            return agent
        listed = (agent.get("session_uids") or []) + (agent.get("linked_session_uids") or []) + (agent.get("linked_session_ids") or [])
        if secondary is None and targets & {s.lower() for s in listed if s}:
            secondary = agent
    return secondary


def canonical_session(api: str, ref: str) -> dict[str, Any] | None:
    """The one session `ref` (a harness UID or a d26 id) names, as the hook, the status line and d26 all resolve it."""
    raw, _ = normalize_session_ref(ref)
    if not raw:
        return None
    try:
        files = api_call(api, "GET", f"/pm/sessions/{quote(raw)}/files")
    except LdError as exc:
        if getattr(exc.__cause__, "code", None) == 404:
            return None
        raise
    sess = files.get("session")
    return sess if isinstance(sess, dict) and sess.get("id") else None


def resolve_session(api: str, ref: str) -> dict[str, Any] | None:
    sess = canonical_session(api, ref)
    if not sess:
        return None
    detail = api_call(api, "GET", f"/sessions/{sess['id']}")
    return detail if (detail.get("session") or {}).get("id") else {"session": sess}


def session_of(detail: dict[str, Any]) -> dict[str, Any]:
    return detail.get("session") or {}


def transcript_harness(session_uid: str) -> str | None:
    """The harness whose transcript of this session is on this host. A session started from another harness inherits its
    environment, so the environment does not tell."""
    uid, home = escape(session_uid), Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    for harness, root, pattern in (
        ("cx", codex, f"sessions/*/*/*/rollout-*-{uid}.jsonl"),
        ("cc", home / ".claude", f"projects/*/{uid}.jsonl"),
        ("agy", home / ".gemini", f"antigravity*/brain/{uid}"),
    ):
        if next(root.glob(pattern), None):
            return harness
    return None


def require_session(api: str, ref: str) -> str:
    detail = resolve_session(api, ref)
    if not detail:
        raise LdError(f"Session not found in d26: {ref}")
    return str(session_of(detail)["id"])


def ingest_stub(api: str, harness: str, session_uid: str, cwd: str | None = None, source_path: str | None = None) -> str:
    """Register a live session with no messages yet (`POST /sessions/live-ingest`); its d26 id."""
    body: dict[str, Any] = {
        "harness": harness, "session_uid": session_uid, "host": platform.node().split(".")[0].lower(),
        "status": "active", "source": "hook", "messages": [],
    }
    if cwd:
        body["cwd"] = cwd
    if source_path:
        body["source_path"] = source_path
    sid = str(api_call(api, "POST", "/sessions/live-ingest", body).get("session_id") or "")
    if not sid:
        raise LdError(f"live-ingest returned no session_id for {session_uid}")
    return sid


def ensure_session(api: str, ref: str, *, harness: str | None = None, cwd: str | None = None, who: str | None = None) -> tuple[str, str, str]:
    """`(session_id, session_uid, harness)`, registering an active stub when d26 does not have the session yet."""
    raw, inferred_harness = normalize_session_ref(ref, harness)
    sess = canonical_session(api, raw)
    if sess:
        return str(sess["id"]), str(sess.get("uid") or raw), str(sess.get("harness") or harness_code(who, inferred_harness))
    eff_harness = transcript_harness(raw) or harness_code(who, inferred_harness)
    if eff_harness == "cli":  # .. a made-up harness makes a second row beside the one the real harness registers
        raise LdError(f"Session {raw} is not in d26 and its harness is unknown: pass --harness (agy, cc, cx, hermes, openclaw)")
    return ingest_stub(api, eff_harness, raw, cwd), raw, eff_harness
# endregion


# region - who is acting
def detect_session() -> str | None:
    """The running harness's exact session/conversation UID from its process environment, only when exactly one harness
    environment is active; never guessed from shared disk state or inherited across nested harnesses."""
    env = os.environ
    present: list[str | None] = []
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_ENTRYPOINT") or env.get("CLAUDE_SESSION_ID"):
        present.append(str(env.get("CLAUDE_SESSION_ID") or "").strip() or None)
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_SANDBOX"):
        present.append(str(env.get("CODEX_THREAD_ID") or "").strip() or None)
    if any(k.startswith(("ANTIGRAVITY_", "AGY_")) for k in env):
        present.append(str(env.get("ANTIGRAVITY_CONVERSATION_ID") or env.get("AGY_CONVERSATION_ID") or "").strip() or None)
    if env.get("OPENCLAW_SESSION_ID"):
        present.append(str(env.get("OPENCLAW_SESSION_ID") or "").strip() or None)
    if env.get("HERMES_SESSION_ID"):
        present.append(str(env.get("HERMES_SESSION_ID") or "").strip() or None)
    return present[0] if len(present) == 1 else None


def detect_who() -> str:
    env = os.environ
    if str(env.get("LD_AGENT_WHO") or "").strip():
        return env["LD_AGENT_WHO"].strip()
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_ENTRYPOINT"):
        return "agent/claude"
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_SANDBOX") or env.get("CODEX_HOME"):
        return "agent/codex"
    if any(k.startswith(("ANTIGRAVITY_", "AGY_")) for k in env):
        return "agent/agy"
    if env.get("OPENCLAW_SESSION_ID") or env.get("OPENCLAW_AGENT"):
        return "agent/openclaw"
    if env.get("HERMES_SESSION_ID") or env.get("HERMES_AGENT"):
        return "agent/hermes"
    return "agent/cli"


def is_generic(name: str | None) -> bool:
    return str(name or "").strip().lower() in GENERIC_ASSIGNEES


def assignee_from_who(who: str) -> tuple[str, str, str | None]:
    """`(assignee_type, assignee, harness)` named by a `who` such as `agent/claude`."""
    if who.strip().lower() in HUMANS:
        return "human", "Alex", None
    suffix = who.strip().split("/", 1)[-1].split(":", 1)[-1].strip()
    if suffix.lower() in HARNESS_DEFAULTS:
        name, harness = HARNESS_DEFAULTS[suffix.lower()]
        return "agent", name, harness
    return "agent", suffix or "Agent", None


def assignee_type_of(name: str) -> str:
    return "human" if name.strip().lower() in HUMANS else "agent"


def harness_code(who: str | None = None, explicit: str | None = None) -> str:
    if explicit:
        low = explicit.strip().lower()
        return HARNESS_DEFAULTS.get(low, (low, low))[1]
    harness = assignee_from_who(who or detect_who())[2]
    return harness if harness in ("cc", "cx", "agy", "hermes", "openclaw") else "cli"


def has_existing_assignee(existing: dict[str, Any]) -> bool:
    """True when an existing task already carries a non-empty assignee (neither blank nor `unassigned`)."""
    assignee = str(existing.get("assignee") or "").strip()
    atype = str(existing.get("assignee_type") or "").strip().lower()
    return bool(assignee) and assignee.lower() != "unassigned" and atype != "unassigned"


def keeps_named_assignee(requested: str | None, existing: dict[str, Any]) -> bool:
    """A generic assignee (`claude`, `codex`, ...) never replaces a named persistent agent already on the task."""
    named = str(existing.get("assignee") or "").strip()
    return bool(requested and requested.strip() and is_generic(requested) and named and not is_generic(named)
                and str(existing.get("assignee_type") or "").lower() != "human")
# endregion


# region - commands
def is_cleared(state: str | None, ruling: str | None = None) -> bool:
    return str(ruling or "").lower() in CLEAR_RULINGS or str(state or "").strip().lower() in CLEAR_STATES


def out(res: Any) -> None:
    print(json.dumps(res, indent=2))


def validate_kind(args: argparse.Namespace) -> str | None:
    """`--kind` of a new work item: required for a task, never defaulted blindly."""
    wtype = str(getattr(args, "type", "task") or "task").lower()
    kind = str(getattr(args, "kind", "") or "").strip().lower() or None
    if kind is not None and kind not in TASK_KINDS:
        raise LdError(f"Invalid --kind {kind!r}. Choose one of: {', '.join(TASK_KINDS)}")
    if wtype == "task" and not kind:
        raise LdError(f"--kind is required when creating a new task. Choose one of: {', '.join(TASK_KINDS)}")
    return kind or (wtype if wtype in ("idea", "experiment") else None)


def create_payload(args: argparse.Namespace, sid: str | None, agent: dict[str, Any] | None) -> dict[str, Any]:
    slug = str((agent or {}).get("slug") or "").strip()
    agent_harness = str((agent or {}).get("harness") or "").strip() or None
    who = args.who or (f"agent/{slug}" if slug else detect_who())
    a_type, a_name, a_harness = assignee_from_who(who)
    explicit, explicit_type, explicit_harness = getattr(args, "assignee", None), getattr(args, "assignee_type", None), getattr(args, "harness", None)
    if explicit:
        assignee, atype = explicit, explicit_type or assignee_type_of(explicit)
        harness = explicit_harness or (agent_harness if slug and explicit.strip().lower() == slug.lower() else a_harness)
    elif explicit_type == "unassigned":
        assignee, atype, harness = None, "unassigned", None
    elif not is_generic(a_name):
        assignee, atype = a_name, explicit_type or a_type
        harness = explicit_harness or (agent_harness if slug and a_name.lower() == slug.lower() else a_harness)
    elif slug:
        assignee, atype, harness = slug, explicit_type or "agent", explicit_harness or agent_harness or a_harness
    else:
        assignee, atype, harness = a_name, explicit_type or a_type, explicit_harness or a_harness
    body: dict[str, Any] = {
        "title": args.title,
        "type": getattr(args, "type", "task"),
        "who": who,
        "assignee_type": atype,
        "work_state": args.state,
        "confidence": 1.0 if getattr(args, "confidence", None) is None else float(args.confidence),
    }
    if assignee is not None:
        body["assignee"] = assignee
    optional = {
        "assignee_harness": harness if atype != "human" else None,
        "kind": validate_kind(args),
        "parent_id": normalize_work_ref(getattr(args, "parent", None)) or None,
        "session_id": sid,
        "evidence": getattr(args, "evidence", None),
        "theme": getattr(args, "theme", None),
        "categories": getattr(args, "category", None),
    }
    body.update({k: v for k, v in optional.items() if v})
    for key in ("outcome", "outcome_summary", "waiting_on", "confidence_reason"):
        if getattr(args, key, None) is not None:
            body[key] = getattr(args, key)
    return body


def _fetch_active_projects_and_epics(api: str) -> list[dict[str, Any]]:
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for work_type in ("epic", "project"):
        for item in api_call(api, "GET", f"/pm/work?status=active&type={work_type}&limit=500").get("items") or []:
            if item.get("type") not in ("epic", "project"):
                continue
            key = str(item.get("id") or item.get("code") or "")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            rows.append(item)
    return rows


def cmd_overview(args: argparse.Namespace) -> None:
    projects = _fetch_active_projects_and_epics(args.api)
    items = api_call(args.api, "GET", "/pm/work?status=active&limit=200").get("items") or []
    open_tasks = [x for x in items if x.get("type") not in ("epic", "project")
                  and str(x.get("work_state") or "active").lower() not in ("completed", "abandoned", "superseded")]
    if args.json:
        return out({"projects": projects, "containers": projects, "open_tasks": open_tasks[:40]})
    print("Active Projects & Epics (closed hierarchy):")
    for p_item in sorted(projects, key=lambda r: str(r.get("path") or r.get("display_name") or "").lower()):
        print(f"  [{p_item['type']}] {work_display_id(p_item)}  {p_item.get('path') or p_item.get('display_name')}")
    print("\nOpen Active Tasks (top 25):")
    for t in open_tasks[:25]:
        print(f"  {work_display_id(t)}  [{t.get('work_state') or t.get('status')} | {t.get('assignee') or 'unassigned'}]  {t.get('path') or t.get('display_name')}")


def cmd_projects(args: argparse.Namespace) -> None:
    rows = _fetch_active_projects_and_epics(args.api)
    rows.sort(key=lambda r: str(r.get("path") or r.get("display_name") or "").lower())
    if args.json:
        return out(rows)
    for r in rows:
        print(f"{work_display_id(r)}\t{r['type']}\t{r.get('path') or r.get('display_name')}")


cmd_containers = cmd_projects


def cmd_search(args: argparse.Namespace) -> None:
    params = {"q": args.query, "limit": args.limit, "include_proposed": "true" if args.include_proposed else "false"}
    items = api_call(args.api, "GET", f"/pm/work?{urlencode(params)}").get("items") or []
    if args.json:
        return out(items)
    for it in items:
        print(f"{work_display_id(it)}\t{it['type']}/{it.get('kind') or '-'}\t{it['status']}/{it.get('work_state') or '-'}\t"
              f"{it.get('assignee') or 'unassigned'}\t{it.get('path') or it.get('display_name')}")


def cmd_session(args: argparse.Namespace) -> None:
    detail = resolve_session(args.api, args.session)
    if not detail:
        raise LdError(f"Session not found in d26: {args.session}")
    sess = session_of(detail)
    files = api_call(args.api, "GET", f"/pm/sessions/{sess['id']}/files")
    if args.json:
        return out({"session": sess, "work_items": files.get("work_items") or [], "files": files.get("files") or []})
    meta = sess.get("meta") or {}
    print(f"Session: {sess['id']}  uid={sess.get('uid') or meta.get('uid')}  harness={sess.get('harness') or meta.get('harness')}")
    print(f"Title:   {sess.get('display_name') or sess.get('title') or '-'}")
    print("\nLinked Work Items:")
    for w in files.get("work_items") or []:
        print(f"  {work_display_id(w, id_key='work_id')}  [{w.get('link_status')} | {w.get('work_state') or '-'} | {w.get('assignee') or 'unassigned'}]  {w.get('work_title')}")
    print("\nLinked Files:")
    for f in files.get("files") or []:
        print(f"  {f.get('link_id')}  [{f.get('link_status')} | {f.get('action')}]  {f.get('rel_path') or f.get('file_uri')}")


def visibility_notice(
    created: dict[str, Any] | None,
    work_node: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Preserve proposal/visibility fields returned by POST /pm/work and detect hidden proposals."""
    src = created if isinstance(created, dict) else {}
    nested = src.get("work") if isinstance(src.get("work"), dict) else {}
    node = work_node if isinstance(work_node, dict) else {}
    meta = (
        node.get("meta") if isinstance(node.get("meta"), dict)
        else nested.get("meta") if isinstance(nested.get("meta"), dict)
        else src.get("meta") if isinstance(src.get("meta"), dict)
        else {}
    )
    has_proposal_key = any(k in d for d in (src, nested) for k in ("proposal", "proposed"))
    proposal = bool(src.get("proposal") or src.get("proposed") or nested.get("proposal") or nested.get("proposed"))
    raw_visible = src.get("visible") if "visible" in src else nested.get("visible")
    waits_because = str(
        src.get("waits_because")
        or nested.get("waits_because")
        or meta.get("waits_because")
        or ""
    ).strip() or None
    warning = str(src.get("warning") or nested.get("warning") or "").strip() or None

    is_hidden = bool(proposal or raw_visible is False or warning or waits_because)
    fields: dict[str, Any] = {}
    if has_proposal_key or is_hidden:
        fields["proposal"] = proposal or (raw_visible is False)
    if raw_visible is not None or is_hidden:
        fields["visible"] = (not is_hidden) if raw_visible is None else bool(raw_visible)
    if waits_because is not None or "waits_because" in src or "waits_because" in nested:
        fields["waits_because"] = waits_because
    if warning is not None or "warning" in src or "warning" in nested:
        fields["warning"] = warning
    return fields, is_hidden


def warn_if_hidden_proposal(fields: dict[str, Any], is_hidden: bool) -> None:
    if not is_hidden:
        return
    detail = str(fields.get("warning") or fields.get("waits_because") or "awaiting Alex's approval").strip()
    print(f"WARNING: task created as hidden proposal (not visible in active lists): {detail}", file=sys.stderr)


def cmd_create(args: argparse.Namespace) -> None:
    validate_kind(args)
    sid = suid = sharn = None
    agent = None
    session_ref = args.session
    auto_linked = False
    if not session_ref and str(args.state or "active").lower() in ("active", "in_progress"):
        session_ref = detect_session()
        auto_linked = bool(session_ref)
    if session_ref:
        sid, suid, sharn = ensure_session(args.api, session_ref, harness=args.harness, who=args.who)
        agent = find_agent(agents(args.api), suid, sid)
        if auto_linked and args.assignee and not is_generic(args.assignee):
            slug = str((agent or {}).get("slug") or "").strip().lower()
            if not slug or args.assignee.strip().lower() != slug:
                # .. creating an active task assigned to someone else: never hijack this session's current work
                sid = suid = sharn = None
                agent = None
    res = api_call(args.api, "POST", "/pm/work", create_payload(args, sid, agent))
    vis_fields, is_hidden = visibility_notice(res)
    if isinstance(res, dict) and vis_fields:
        res = {**res, **vis_fields}
    warn_if_hidden_proposal(vis_fields, is_hidden)
    if suid and sid:
        node = res.get("work") if isinstance(res.get("work"), dict) else res
        work_id = str(node.get("id") or res.get("id") or "").strip()
        state = str(node.get("work_state") or args.state or "active").lower()
        current = None if (is_hidden or is_cleared(state)) else work_summary(node, work_id=work_id, title=args.title, work_state=state, kind=args.kind)
        slug = str((agent or {}).get("slug") or session_entry(suid).get("agent_slug") or "").strip()
        bind_session(suid, sid, sharn, current, session_state(args.api, sid)["tasks"], agent_slug=slug or None)
    out(res)


def cmd_update(args: argparse.Namespace) -> None:
    who = args.who or detect_who()
    work_ref = normalize_work_ref(args.work_id)
    body: dict[str, Any] = {"who": who}
    sid = suid = sharn = None
    if args.session:
        sid, suid, sharn = ensure_session(args.api, args.session, harness=args.harness, who=who)
        body["session_id"] = sid
    if args.ruling:
        body["ruling"] = args.ruling
    if args.state is not None:
        body["work_state"] = args.state or None
    elif args.ruling in RULING_STATES:
        body["work_state"] = RULING_STATES[args.ruling]
    for key, val in (("status", args.status), ("title", args.title), ("kind", args.kind), ("why", args.why), ("superseded_by", normalize_work_ref(args.superseded_by) if args.superseded_by else None)):
        if val:
            body[key] = val
    if args.parent is not None:
        body["parent_id"] = normalize_work_ref(args.parent) or None
    if args.evidence is not None:
        body["evidence"] = args.evidence

    need_existing = (
        bool(args.assignee and args.assignee.strip() and is_generic(args.assignee))
        or (args.assignee is None and args.assignee_type in ("agent", "human"))
        or (args.assignee is None and args.harness is not None and bool(args.session))
    )
    existing = work(args.api, work_ref) if need_existing else {}
    if not keeps_named_assignee(args.assignee, existing):
        existing_assignee = str(existing.get("assignee") or "").strip()
        existing_atype = str(existing.get("assignee_type") or "").strip().lower()
        if args.assignee_type:
            body["assignee_type"] = args.assignee_type
            if (
                args.assignee is None
                and args.assignee_type in ("agent", "human")
                and has_existing_assignee(existing)
                and existing_atype in ("", args.assignee_type)
            ):
                body["assignee"] = existing_assignee
        if args.assignee is not None:
            body["assignee"] = args.assignee
        if args.harness is not None:
            if not (args.session and args.assignee is None and has_existing_assignee(existing)):
                body["assignee_harness"] = args.harness
    for key in ("blocker_reason", "outcome", "outcome_summary", "waiting_on", "confidence_reason"):
        if getattr(args, key) is not None:
            body[key] = getattr(args, key)
    if args.confidence is not None:
        body["confidence"] = float(args.confidence)
    res = api_call(args.api, "PATCH", f"/pm/work/{quote(work_ref)}", body)

    node = res.get("work") if isinstance(res, dict) and isinstance(res.get("work"), dict) else (res if isinstance(res, dict) else {})
    canonical_id = str(node.get("id") or res.get("id") or work_ref).strip()
    state = str(node.get("work_state") or body.get("work_state") or "").lower()
    cleared = is_cleared(state, args.ruling)
    if suid and sid:
        bind_session(suid, sid, sharn, None if cleared else work_summary(node, work_id=canonical_id, work_state=state))
    else:
        mirror_work_update(canonical_id, node, cleared=cleared)
    out(res)


def link_body(who: str, from_id: str, to_id: str, evidence: str, done: list[str] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"type": "link", "from_id": from_id, "to_id": to_id, "who": who, "confidence": 1.0}
    if evidence:
        body["evidence"] = evidence
    done = [d for d in done or [] if str(d).strip()]
    if done:
        body["done"] = done
    return body


def cmd_link(args: argparse.Namespace) -> None:
    who = args.who or detect_who()
    if args.link_id:
        body: dict[str, Any] = {"who": who}
        body.update({k: v for k, v in (("ruling", args.ruling), ("to_id", normalize_work_ref(args.to) if args.to else None), ("why", args.why)) if v})
        return out(api_call(args.api, "PATCH", f"/pm/links/{args.link_id}", body))
    if args.message:
        if not args.work:
            raise LdError("Pass --work <work-code-or-uuid> with --message <message-uuid>")
        return out(api_call(args.api, "POST", "/pm/links", link_body(who, args.message.strip(), normalize_work_ref(args.work), args.evidence, args.done)))
    if not args.session or not args.work:
        raise LdError("Pass either --link-id (to update), --message + --work, or --session + --work (to create/promote)")
    sid, suid, sharn = ensure_session(args.api, args.session, who=who)
    work_ref = normalize_work_ref(args.work)
    res = api_call(args.api, "POST", "/pm/links", link_body(who, sid, work_ref, args.evidence, args.done))
    node = work(args.api, work_ref)
    canonical_id = str(node.get("id") or work_ref).strip()
    state = str(node.get("work_state") or "active").lower()
    current = None if is_cleared(state) else work_summary(node, work_id=canonical_id, work_state=state)
    bind_session(suid, sid, sharn, current, session_state(args.api, sid)["tasks"])
    out(res)


def register(args: argparse.Namespace) -> dict[str, Any]:
    """Register the session, link an existing task or create one, make it the session's current task, sync the cache."""
    if not args.work and not args.title:
        raise LdError("Pass either --work <task-uuid> or --title <task title>")
    if not args.work:
        validate_kind(args)
    raw_who = args.who or detect_who()
    sid, suid, sharn = ensure_session(args.api, args.session, harness=args.harness, cwd=args.cwd, who=raw_who)
    agent = find_agent(agents(args.api), suid, sid)
    slug = str((agent or {}).get("slug") or "").strip()
    agent_harness = str((agent or {}).get("harness") or "").strip() or None
    who = args.who or (f"agent/{slug}" if slug else raw_who)

    created: dict[str, Any] | None = None
    if args.work:
        work_id = normalize_work_ref(args.work)
        if args.state:
            existing = work(args.api, work_id)
            patch: dict[str, Any] = {"who": who, "work_state": args.state, "confidence": 1.0}
            if args.assignee is not None:
                if not keeps_named_assignee(args.assignee, existing):
                    patch["assignee"] = args.assignee
                    if args.assignee_type or args.assignee.strip():
                        patch["assignee_type"] = args.assignee_type or assignee_type_of(args.assignee)
                    if args.harness and patch.get("assignee_type") != "human":
                        patch["assignee_harness"] = args.harness
            elif existing and not has_existing_assignee(existing) and args.assignee_type != "unassigned":
                a_type, a_name, a_harness = assignee_from_who(who)
                if not is_generic(a_name):
                    eff_assignee, eff_atype = a_name, args.assignee_type or a_type
                    eff_harness = args.harness or (agent_harness if slug and a_name.lower() == slug.lower() else a_harness)
                elif slug:
                    eff_assignee, eff_atype = slug, args.assignee_type or "agent"
                    eff_harness = args.harness or agent_harness
                else:
                    eff_assignee, eff_atype = a_name, args.assignee_type or a_type
                    eff_harness = args.harness or a_harness
                patch.update({"assignee_type": eff_atype, "assignee": eff_assignee})
                if eff_harness and eff_atype != "human":
                    patch["assignee_harness"] = eff_harness
            if args.evidence:
                patch["why"] = args.evidence
            api_call(args.api, "PATCH", f"/pm/work/{quote(work_id)}", patch)
        api_call(args.api, "POST", "/pm/links", link_body(who, sid, work_id, args.evidence or f"Registered live session {suid}"))
    else:
        created = api_call(args.api, "POST", "/pm/work", create_payload(args, sid, agent))
        node = created.get("work") if isinstance(created.get("work"), dict) else created
        work_id = str(node.get("id") or created.get("id") or "")

    node = work(args.api, work_id)
    canonical_id = str(node.get("id") or work_id).strip()
    work_code = str(node.get("code") or (created or {}).get("code") or "").strip().upper() or None
    vis_fields, is_hidden = visibility_notice(created, node) if created is not None else ({}, False)
    warn_if_hidden_proposal(vis_fields, is_hidden)
    state = str(node.get("work_state") or args.state or "active").lower()
    current = None if (is_hidden or is_cleared(state)) else work_summary(node, work_id=canonical_id, title=args.title or "", work_state=state, kind=args.kind)
    if current is not None:
        api_call(args.api, "PATCH", f"/pm/sessions/{sid}/current-work", {"work_id": current["id"], "who": who})
    tasks = session_state(args.api, sid)["tasks"]
    if not is_hidden and not any(t["id"] == canonical_id for t in tasks):
        tasks.append({**work_summary(node, work_id=canonical_id, title=args.title or "", work_state=state, kind=args.kind), "link_status": "active"})
    cached = session_entry(suid)
    bind_session(suid, sid, sharn, current, tasks, cwd=args.cwd or cached.get("cwd"), agent_slug=slug or cached.get("agent_slug") or None)
    result: dict[str, Any] = {
        "ok": True,
        "session_id": sid,
        "session_uid": suid,
        "work_id": canonical_id,
        **({"code": work_code} if work_code else {}),
        "current_work_id": current["id"] if current else None,
        "current_work": current,
        "work": node,
        "tasks": tasks,
    }
    if vis_fields:
        result.update(vis_fields)
    return result


def cmd_register(args: argparse.Namespace) -> None:
    out(register(args))


def cmd_switch(args: argparse.Namespace) -> None:
    who = args.who or detect_who()
    cached_entry = session_entry(args.session.strip())
    prev = normalize_work_ref(args.prev_work or cached_entry.get("active_work_id") or "")
    prev_code = str((cached_entry.get("current_work") or {}).get("code") or "").strip().upper()
    target_ref = normalize_work_ref(args.work or "")
    prev_updated = None
    if prev and target_ref not in (prev, prev_code) and args.prev_state:
        body: dict[str, Any] = {"who": who, "work_state": args.prev_state, "confidence": 1.0,
                                "why": args.prev_summary or "Switched to another task in session"}
        if args.prev_outcome:
            body["outcome"] = args.prev_outcome
        if args.prev_summary:
            body["outcome_summary"] = args.prev_summary
        prev_updated = api_call(args.api, "PATCH", f"/pm/work/{quote(prev)}", body)
    res = register(args)
    if res["current_work_id"] is None:  # .. register already made an open task current in d26
        api_call(args.api, "PATCH", f"/pm/sessions/{res['session_id']}/current-work", {"work_id": None, "who": who})
    if prev_updated is not None:
        res["previous_updated"] = prev_updated
    out(res)


def cmd_ignore(args: argparse.Namespace) -> None:
    uid, inferred_harness = normalize_session_ref(args.session, args.harness)
    now = time.time()
    state = update_session(uid, {
        "harness": session_entry(uid).get("harness") or harness_code(args.who, inferred_harness),
        "ignored": True,
        "ignore_reason": args.reason,
        "active_work_id": None,
        "active_work_ids": [],
        "current_work": None,
        "current_work_updated_at": now,
        "last_checked_at": now,
    })
    out({"ok": True, "session_uid": uid, "state": state})


def cmd_file(args: argparse.Namespace) -> None:
    who = args.who or detect_who()
    host = (args.host or platform.node().split(".")[0]).lower()
    sid = require_session(args.api, args.session) if args.session else None
    results = []
    for raw in args.path:
        body: dict[str, Any] = {"who": who, "path": str(Path(raw).resolve()) if Path(raw).exists() else raw, "host": host, "changed": bool(args.changed)}
        body.update({k: v for k, v in (("work_id", normalize_work_ref(args.work) if args.work else None), ("session_id", sid), ("evidence", args.evidence)) if v})
        results.append(api_call(args.api, "POST", "/pm/file-links", body))
    out(results if len(results) > 1 else results[0])


def cmd_file_link(args: argparse.Namespace) -> None:
    body: dict[str, Any] = {"who": args.who or detect_who()}
    body.update({k: v for k, v in (("ruling", args.ruling), ("to_id", normalize_work_ref(args.to) if args.to else None), ("why", args.why)) if v})
    if args.changed is not None:
        body["changed"] = args.changed
    out(api_call(args.api, "PATCH", f"/pm/file-links/{args.link_id}", body))


def cmd_merge(args: argparse.Namespace) -> None:
    body: dict[str, Any] = {"target_work_id": normalize_work_ref(args.into), "who": args.who or detect_who()}
    if args.why:
        body["why"] = args.why
    out(api_call(args.api, "POST", f"/pm/work/{quote(normalize_work_ref(args.work_id))}/merge", body))


def cmd_handoff(args: argparse.Namespace) -> None:
    who = args.who or detect_who()
    wid = normalize_work_ref(args.work_id)
    assignee = args.to.strip() or "Alex"
    body: dict[str, Any] = {
        "who": who, "work_state": "active", "assignee_type": "human", "assignee": assignee,
        "waiting_on": args.waiting_on.strip(), "outcome_summary": args.summary.strip(), "confidence": 1.0,
    }
    if args.parent is not None:
        body["parent_id"] = normalize_work_ref(args.parent) or None
    patched = api_call(args.api, "PATCH", f"/pm/work/{quote(wid)}", body)
    canonical_id = str((patched.get("work") if isinstance(patched, dict) and isinstance(patched.get("work"), dict) else patched).get("id") or wid) if isinstance(patched, dict) else wid
    res: dict[str, Any] = {"ok": True, "work": patched}
    if args.session:
        sid, suid, sharn = ensure_session(args.api, args.session, who=who)
        res["session_link"] = api_call(args.api, "POST", "/pm/links", link_body(
            who, sid, canonical_id, args.evidence or f"Handed off to {assignee}: {args.waiting_on.strip()}"))
        api_call(args.api, "PATCH", f"/pm/sessions/{sid}/current-work", {"work_id": None, "who": who})
        bind_session(suid, sid, sharn, None, session_state(args.api, sid)["tasks"])
    else:
        mirror_work_update(canonical_id, res["work"] if isinstance(res["work"], dict) else {}, cleared=True)
    if args.message:
        res["message_link"] = api_call(args.api, "POST", "/pm/links", link_body(
            who, args.message.strip(), canonical_id, args.evidence or f"Handoff to {assignee}: {args.waiting_on.strip()}"))
    out(res)


def cmd_classify(args: argparse.Namespace) -> None:
    sid = require_session(args.api, args.session)
    out(api_call(args.api, "POST", f"/pm/sessions/{sid}/classify", {"force": not args.no_force, "dry_run": args.dry_run}))


def cmd_roadmap(args: argparse.Namespace) -> None:
    agent = (args.agent or "").strip()
    if args.set_file:
        if not agent:
            raise LdError("--agent is required when updating a roadmap with --set-file")
        payload = json.loads(Path(args.set_file).read_text(encoding="utf-8"))
        if args.who and "updated_by" not in payload:
            payload["updated_by"] = args.who
        res = api_call(args.api, "PUT", f"/pm/roadmap?agent={quote(agent)}", payload)
        if args.json:
            out(res)
            return
        print(res.get("context_markdown") or json.dumps(res, indent=2))
        return
    if args.set_tier is not None:
        if not agent:
            raise LdError("--agent is required when updating a tier with --set-tier")
        if not args.label:
            raise LdError("--label is required with --set-tier")
        cur = api_call(args.api, "GET", f"/pm/roadmap?agent={quote(agent)}")
        tiers = []
        replaced = False
        target_rank = 99 if args.other else int(args.set_tier)
        refs = [r.strip() for r in (args.work or "").split(",") if r.strip()]
        new_tier = {
            "rank": target_rank,
            "tier": "Other" if args.other else (args.tier or f"P{target_rank}"),
            "label": args.label.strip(),
            "status": (args.status or "active").strip(),
            "is_other": bool(args.other),
            "notes": (args.notes or "").strip() or None,
            "work_codes": refs,
        }
        for t in (cur.get("tiers") or []):
            same = (bool(t.get("is_other")) and args.other) or (not args.other and not t.get("is_other") and int(t.get("rank") or 0) == target_rank)
            if same:
                tiers.append(new_tier)
                replaced = True
            else:
                tiers.append({
                    "rank": t.get("rank"),
                    "tier": t.get("tier"),
                    "label": t.get("label"),
                    "status": t.get("status") or "active",
                    "is_other": bool(t.get("is_other")),
                    "notes": t.get("notes"),
                    "work_ids": t.get("work_ids") or [],
                    "work_codes": t.get("unresolved_refs") or [],
                })
        if not replaced:
            tiers.append(new_tier)
        payload: dict[str, Any] = {
            "title": cur.get("title"),
            "confirmed_at": cur.get("confirmed_at"),
            "global_goals": cur.get("global_goals") or [],
            "dev_workers": cur.get("dev_workers") or [],
            "updated_by": args.who or agent,
            "tiers": tiers,
        }
        cur_ns = cur.get("north_star")
        if cur_ns is not None and str(cur_ns).strip() and str(cur_ns).strip().lower() not in ("none", "null"):
            payload["north_star"] = str(cur_ns).strip()
        res = api_call(args.api, "PUT", f"/pm/roadmap?agent={quote(agent)}", payload)
        if args.json:
            out(res)
            return
        print(res.get("context_markdown") or json.dumps(res, indent=2))
        return

    path = f"/pm/roadmap?agent={quote(agent)}" if agent else "/pm/roadmap"
    res = api_call(args.api, "GET", path)
    if args.json:
        out(res)
        return
    if "roadmaps" in res:
        for rm in res.get("roadmaps") or []:
            print(rm.get("context_markdown") or f"({rm.get('agent')}: empty)")
            print()
        return
    print(res.get("context_markdown") or json.dumps(res, indent=2))


_PRIORITY_RANK: dict[str, int] = {"urgent": 0, "critical": 0, "high": 1, "medium": 2, "normal": 2, "low": 3}
_STATE_RANK: dict[str, int] = {"in_progress": 0, "active": 1, "blocked": 2, "planned": 3, "suspended": 4, "paused": 4}


def _short_ts(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return "-"
    s = s.replace("T", " ")
    return s[:16] if len(s) >= 16 else s


def _clip(text: Any, limit: int, *, full: bool = False) -> str:
    cleaned = " ".join(str(text or "").split())
    if full or len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _work_code_of(item: dict[str, Any]) -> str:
    data = item.get("data") if isinstance(item.get("data"), dict) else {}
    return str(item.get("code") or item.get("work_code") or data.get("code") or "").strip().upper()


def cmd_get(args: argparse.Namespace) -> None:
    """Instant task lookup by readable code (e.g. LD-609, FIN-234) or UUID (`GET /pm/work/{ref}`)."""
    work_ref = normalize_work_ref(args.work_id)
    res = api_call(args.api, "GET", f"/pm/work/{quote(work_ref)}")
    if args.json:
        return out(res)
    w = res.get("work") if isinstance(res, dict) and isinstance(res.get("work"), dict) else {}
    if not w:
        raise LdError(f"Work item not found: {work_ref}")
    data = w.get("data") if isinstance(w.get("data"), dict) else {}
    code = _work_code_of(w)
    title = str(w.get("display_name") or w.get("title") or w.get("id") or work_ref)
    header = f"{code}  {title}  ({w.get('id')})" if code else f"{w.get('id')}  {title}"
    print(header)
    if path := str(w.get("path") or "").strip():
        print(f"Path:        {path}")
    state = str(w.get("work_state") or data.get("state") or w.get("status") or "-").strip()
    status = str(w.get("status") or "-").strip()
    wtype = str(w.get("type") or "task").strip()
    wkind = str(w.get("kind") or "-").strip()
    prio = str(w.get("priority") or data.get("priority") or "").strip()
    state_line = f"State:       {state} ({status})  type={wtype}/{wkind}"
    if prio:
        state_line += f"  priority={prio}"
    print(state_line)
    assignee = str(w.get("assignee") or data.get("assignee") or "unassigned").strip()
    atype = str(w.get("assignee_type") or data.get("assignee_type") or "").strip()
    aharness = str(w.get("assignee_harness") or data.get("assignee_harness") or "").strip()
    if atype and assignee.lower() != "unassigned":
        suffix = f"{atype}/{aharness}" if aharness else atype
        print(f"Assignee:    {assignee} ({suffix})")
    else:
        print(f"Assignee:    {assignee}")
    if waiting := str(w.get("waiting_on") or data.get("waiting_on") or "").strip():
        print(f"Waiting on:  {waiting}")
    if blocker := str(w.get("blocker_reason") or data.get("blocker_reason") or "").strip():
        print(f"Blocker:     {blocker}")
    outcome = str(w.get("outcome") or data.get("outcome") or "").strip()
    outcome_summary = str(w.get("outcome_summary") or data.get("outcome_summary") or "").strip()
    if outcome or outcome_summary:
        parts = [p for p in (outcome, outcome_summary) if p]
        print(f"Outcome:     {' — '.join(parts)}")
    full = bool(getattr(args, "full", False))
    if descr := str(data.get("description") or "").strip():
        print(f"Description: {_clip(descr, 320, full=full)}")

    entities = [
        e for e in (res.get("entities") or [])
        if isinstance(e, dict) and str(e.get("type") or "").lower() != "agent"
    ]
    if entities:
        print(f"\nLinked Entities ({len(entities)}):")
        shown = entities if full else entities[:12]
        for e in shown:
            ekind = f"/{e['kind']}" if e.get("kind") else ""
            sub = f"  [{e['subtitle']}]" if e.get("subtitle") else ""
            print(f"  - [{e.get('type') or 'entity'}{ekind}] {e.get('title') or e.get('id')}{sub}  ({e.get('link_type') or 'references'})")
        if not full and len(entities) > len(shown):
            print(f"  … +{len(entities) - len(shown)} more (pass --full)")

    sessions = [s for s in (res.get("sessions") or []) if isinstance(s, dict)]
    if sessions:
        print(f"\nLinked Sessions ({len(sessions)}):")
        shown_s = sessions if full else sessions[:5]
        for s in shown_s:
            label = str(s.get("display_name") or s.get("uid") or s.get("session_id") or "-")
            host = str(s.get("host") or "-")
            msgs = int(s.get("stored_messages") or 0)
            cfiles = int(s.get("changed_files_count") or 0)
            print(f"  - {label}  host={host}  msgs={msgs}  changed_files={cfiles}  [{s.get('link_status') or 'active'}]")
        if not full and len(sessions) > len(shown_s):
            print(f"  … +{len(sessions) - len(shown_s)} more (pass --full)")

    files = [f for f in (res.get("files") or []) if isinstance(f, dict)]
    if files:
        changed = [f for f in files if f.get("changed") or f.get("action") == "changed"]
        pick = changed or files
        shown_f = pick if full else pick[:6]
        print(f"\nLinked Files ({len(files)} total, {len(changed)} changed):")
        for f in shown_f:
            print(f"  - {f.get('rel_path') or f.get('file_uri') or f.get('title') or f.get('id')}")
        if not full and len(pick) > len(shown_f):
            print(f"  … +{len(pick) - len(shown_f)} more (pass --full)")


def _agent_active_queue(api: str, slug: str, limit: int) -> list[dict[str, Any]]:
    """Fetch open active tasks assigned to `slug`, ordered by priority, state, and recency."""
    params = urlencode({"assignee": slug, "status": "active", "limit": max(50, limit * 3)})
    items = api_call(api, "GET", f"/pm/work?{params}").get("items") or []
    open_tasks = [
        it for it in items
        if isinstance(it, dict)
        and str(it.get("type") or "task").lower() not in ("epic", "project")
        and str(it.get("work_state") or "active").lower() not in CLOSED_STATES
    ]

    def _sort_key(it: dict[str, Any]) -> tuple[int, int, str]:
        data = it.get("data") if isinstance(it.get("data"), dict) else {}
        prio = str(it.get("priority") or data.get("priority") or "").strip().lower()
        st = str(it.get("work_state") or data.get("state") or "active").strip().lower()
        upd = str(it.get("updated") or it.get("work_updated") or "")
        return (_PRIORITY_RANK.get(prio, 9), _STATE_RANK.get(st, 9), "" if not upd else upd)

    # Sort priority asc, state asc, updated desc
    open_tasks.sort(key=lambda it: str(it.get("updated") or it.get("work_updated") or ""), reverse=True)
    open_tasks.sort(key=lambda it: _sort_key(it)[:2])
    return open_tasks[:limit]


def _print_next_roadmap(rm: dict[str, Any], limit: int) -> None:
    agent = str(rm.get("agent") or "pm")
    title = str(rm.get("title") or f"{agent} Priority Roadmap")
    conf = str(rm.get("confirmed_at") or "").strip()
    print(f"Next Priorities ({agent}) — {title}" + (f" [confirmed {conf}]" if conf else ""))
    raw_ns = rm.get("north_star")
    if raw_ns is not None:
        ns = str(raw_ns).strip()
        if ns and ns.lower() not in ("none", "null"):
            print(f"North Star: {ns}")
    tiers = [t for t in (rm.get("tiers") or []) if isinstance(t, dict)]
    if tiers:
        print("\nPersisted Priority Tiers:")
        for t in tiers[:limit]:
            t_lbl = str(t.get("tier") or f"P{t.get('rank') or '?'}")
            t_st = str(t.get("status") or "active")
            refs = [
                work_display_id(w) if isinstance(w, dict) else str(w)
                for w in (t.get("work_items") or t.get("work_codes") or t.get("unresolved_refs") or [])
            ]
            ref_str = f"  ({', '.join(refs[:6])})" if refs else ""
            print(f"  {t_lbl} [{t_st}] {t.get('label') or '-'}{ref_str}")
    queue = [q for q in (rm.get("active_dev_queue") or []) if isinstance(q, dict)]
    if queue:
        print(f"\nActive Queue (top {min(len(queue), limit)} of {len(queue)}):")
        for q in queue[:limit]:
            code = work_display_id(q)
            st = str(q.get("work_state") or q.get("status") or "active")
            prio = str(q.get("priority") or "").upper()
            tag = f"{st} {prio}".strip()
            who = str(q.get("assignee") or "unassigned")
            wait = f" [waiting_on={q['waiting_on']}]" if q.get("waiting_on") else ""
            print(f"  - [{tag}] {code}: {q.get('title') or q.get('display_name') or code} @{who}{wait}")
    elif not tiers:
        print("  (No persisted priority tiers or active dev queue items.)")


def cmd_next(args: argparse.Namespace) -> None:
    """Fast 'what's next' priority shortcut reading `/pm/roadmap` (or active assigned queue for non-PM agents)."""
    agent = (args.agent or "").strip()
    if not agent:
        if cur_uid := detect_session():
            try:
                found = find_agent(agents(args.api), cur_uid)
                if found and found.get("slug"):
                    agent = str(found["slug"]).strip()
            except Exception:
                agent = ""
    limit = max(1, int(args.limit or 15))
    if agent:
        rm = api_call(args.api, "GET", f"/pm/roadmap?agent={quote(agent)}")
        has_tiers = bool(rm.get("has_persisted_roadmap") and rm.get("tiers"))
        has_dev_q = bool(rm.get("active_dev_queue"))
        if has_tiers or has_dev_q:
            if args.json:
                return out(rm)
            _print_next_roadmap(rm, limit)
            return
        queue = _agent_active_queue(args.api, agent, limit)
        if args.json:
            return out({"agent": agent, "source": "assignee_queue", "roadmap": rm, "queue": queue})
        print(f"Next Active Tasks (@{agent}, top {len(queue)}):")
        if not queue:
            print("  (No open active tasks assigned.)")
            return
        for it in queue:
            data = it.get("data") if isinstance(it.get("data"), dict) else {}
            code = work_display_id(it)
            st = str(it.get("work_state") or data.get("state") or "active")
            prio = str(it.get("priority") or data.get("priority") or "").upper()
            tag = f"{st} {prio}".strip()
            wait = f" [waiting_on={it['waiting_on']}]" if it.get("waiting_on") else ""
            print(f"  - [{tag}] {code}: {it.get('display_name') or it.get('title') or code}{wait}")
        return

    res = api_call(args.api, "GET", "/pm/roadmap")
    if args.json:
        return out(res)
    roadmaps = res.get("roadmaps") if isinstance(res, dict) and "roadmaps" in res else [res]
    for idx, rm in enumerate(roadmaps):
        if not isinstance(rm, dict):
            continue
        if idx:
            print()
        _print_next_roadmap(rm, limit)


def _detect_session_from_cwd(api: str) -> str | None:
    """Resolve current session from local `task_state.json` CWD match or recent d26 session on this host+CWD."""
    cwd_norm = os.path.normcase(os.path.abspath(os.getcwd()))
    sessions = load_json(_state_file()).get("sessions") or {}
    best_uid: str | None = None
    best_ts = ""
    for uid, entry in sessions.items():
        if not isinstance(entry, dict):
            continue
        ecwd = str(entry.get("cwd") or "").strip()
        if not ecwd:
            continue
        if os.path.normcase(os.path.abspath(ecwd)) == cwd_norm:
            ts = str(entry.get("updated_at") or "")
            if ts >= best_ts:
                best_ts = ts
                best_uid = str(entry.get("session_id") or uid)
    if best_uid:
        return best_uid
    host = platform.node().split(".")[0].lower()
    params = urlencode({"host": host, "cwd": os.getcwd(), "sort": "recent_desc", "limit": 5})
    items = api_call(api, "GET", f"/sessions?{params}").get("items") or []
    for it in items:
        if isinstance(it, dict) and it.get("id"):
            return str(it["id"])
    return None


def cmd_messages(args: argparse.Namespace) -> None:
    """Fetch recent messages of the current (or specified) session via `/sessions/{id}/messages`."""
    ref = (args.session or "").strip() or detect_session() or _detect_session_from_cwd(args.api)
    if not ref:
        raise LdError("Could not detect current session from env or CWD; pass --session <uid_or_id>")
    detail = resolve_session(args.api, ref)
    if not detail:
        raise LdError(f"Session not found in d26: {ref}")
    sess = session_of(detail)
    sid = str(sess["id"])
    limit = max(1, min(500, int(args.limit or 20)))

    def _fetch(offset_val: int) -> dict[str, Any]:
        qp: dict[str, Any] = {"limit": limit, "offset": max(0, offset_val)}
        if args.kind:
            qp["kind"] = args.kind.strip()
        if args.q:
            qp["q"] = args.q.strip()
        return api_call(args.api, "GET", f"/sessions/{quote(sid)}/messages?{urlencode(qp)}")

    if args.offset is not None or args.from_start:
        eff_offset = max(0, int(args.offset or 0))
        res = _fetch(eff_offset)
    else:
        first = _fetch(0)
        total = int(first.get("total") or 0)
        if total > limit:
            eff_offset = max(0, total - limit)
            res = _fetch(eff_offset)
        else:
            eff_offset = 0
            res = first

    items = [m for m in (res.get("items") or []) if isinstance(m, dict)]
    total = int(res.get("total") or len(items))
    if args.json:
        return out({
            "session": sess,
            "total": total,
            "offset": eff_offset,
            "limit": limit,
            "kind_counts": res.get("kind_counts") or {},
            "items": items,
        })
    meta = sess.get("meta") if isinstance(sess.get("meta"), dict) else {}
    uid = sess.get("uid") or meta.get("uid") or sid
    harness = sess.get("harness") or meta.get("harness") or "-"
    print(f"Session: {sid} ({harness}:{uid}) — showing {len(items)} of {total} messages (offset {eff_offset})")
    if not items:
        print("  (No stored messages.)")
        return
    full = bool(getattr(args, "full", False))
    for msg in items:
        mdata = msg.get("data") if isinstance(msg.get("data"), dict) else {}
        role = str(mdata.get("role") or msg.get("kind") or "message").strip()
        ts = _short_ts(msg.get("ts") or msg.get("created"))
        content = mdata.get("content") or msg.get("title") or ""
        mid = str(msg.get("id") or "")[:8]
        print(f"  [{ts}] {role:10s} ({mid}): {_clip(content, 240, full=full)}")


def cmd_entity(args: argparse.Namespace) -> None:
    """Look up a canonical Named Entity (by query or UUID) and show its linked tasks, bugs, and pages."""
    query = str(args.query or "").strip()
    if not query:
        raise LdError("Pass a Named Entity query (e.g. fs.locations, Locations, Finance) or UUID")
    limit = max(1, min(100, int(args.limit or 10)))
    matches: list[dict[str, Any]] = []
    if UUID_RE.match(query):
        detail = api_call(args.api, "GET", f"/named-entities/{quote(query.lower())}")
        ent = detail.get("entity") if isinstance(detail, dict) and isinstance(detail.get("entity"), dict) else {}
        if ent:
            matches = [ent]
    else:
        qp: dict[str, Any] = {"q": query, "limit": limit, "entity_type": (args.types or "all").strip()}
        search_res = api_call(args.api, "GET", f"/named-entities?{urlencode(qp)}")
        matches = [m for m in (search_res.get("items") or []) if isinstance(m, dict)]
        if not matches:
            if args.json:
                return out({"query": query, "matches": [], "entity": None, "work_items": [], "relations": []})
            print(f"No Named Entities found matching: {query}")
            return
        ql = query.lower()
        def _is_exact_active(m: dict[str, Any]) -> bool:
            if str(m.get("status") or "").lower() != "active":
                return False
            cands = [
                m.get("title"),
                m.get("table_name"),
                m.get("route"),
                m.get("permalink"),
                *(m.get("aliases") or ()),
            ]
            return any(str(c or "").strip().lower() == ql for c in cands)

        if str(matches[0].get("status") or "").lower() != "active":
            exact_active_idx = next((i for i, m in enumerate(matches) if _is_exact_active(m)), None)
            if exact_active_idx is not None:
                matches = [matches[exact_active_idx], *matches[:exact_active_idx], *matches[exact_active_idx + 1:]]
        top_id = str(matches[0]["id"])
        detail = api_call(args.api, "GET", f"/named-entities/{quote(top_id)}")

    ent = detail.get("entity") if isinstance(detail, dict) and isinstance(detail.get("entity"), dict) else (matches[0] if matches else {})
    work_items = [w for w in (detail.get("work_items") or []) if isinstance(w, dict)]
    work_items.sort(
        key=lambda w: (
            1 if str(w.get("work_state") or w.get("status") or "").strip().lower() in CLOSED_STATES else 0,
            _STATE_RANK.get(str(w.get("work_state") or "").strip().lower(), 5),
        )
    )
    relations = [r for r in (detail.get("relations") or []) if isinstance(r, dict)]
    specs = [s for s in (detail.get("specifications") or []) if isinstance(s, dict)]
    if args.json:
        return out({
            "query": query,
            "matches": matches,
            "entity": ent,
            "work_items": work_items,
            "work_groups": detail.get("work_groups") or {},
            "relations": relations,
            "associated_groups": detail.get("associated_groups") or [],
            "specifications": specs,
        })

    ekind = f"/{ent['kind']}" if ent.get("kind") else ""
    print(f"{ent.get('title') or ent.get('id')}  [{ent.get('type') or 'entity'}{ekind} | {ent.get('status') or 'active'}]  id={ent.get('id')}")
    if ent.get("table_name"):
        print(f"Table:       {ent['table_name']}")
    if perm := (ent.get("permalink") or ent.get("route")):
        print(f"Route:       {perm}")
    if ent.get("slug"):
        print(f"Slug:        {ent['slug']}")
    if ent.get("aliases"):
        print(f"Aliases:     {', '.join(str(a) for a in ent['aliases'])}")
    if ent.get("named_entity_category"):
        print(f"Category:    {ent['named_entity_category']}")
    full = bool(getattr(args, "full", False))
    if ent.get("description"):
        print(f"Description: {_clip(ent['description'], 280, full=full)}")

    print(f"\nLinked Tasks & Bugs ({len(work_items)}):")
    if not work_items:
        print("  (None)")
    else:
        shown_w = work_items if full else work_items[:15]
        for w in shown_w:
            code = work_display_id(w)
            st = str(w.get("work_state") or w.get("status") or "-")
            wk = str(w.get("kind") or w.get("type") or "-")
            who = f" @{w['assignee']}" if w.get("assignee") else ""
            print(f"  - [{st} | {wk}] {code}: {w.get('title') or code}{who}")
        if not full and len(work_items) > len(shown_w):
            print(f"  … +{len(work_items) - len(shown_w)} more (pass --full)")

    # Show linked pages, tables, features, products, modules, software cleanly
    seen_rel: set[str] = set()
    linked_pages: list[dict[str, Any]] = []
    for r in relations:
        rid = str(r.get("record_id") or "")
        if not rid or rid in seen_rel:
            continue
        seen_rel.add(rid)
        if str(r.get("record_type") or "") in ("component", "feature", "product", "module", "software", "process"):
            linked_pages.append(r)
    if linked_pages:
        print(f"\nLinked Pages, Tables & Components ({len(linked_pages)}):")
        shown_p = linked_pages if full else linked_pages[:15]
        for r in shown_p:
            rk = f"/{r['record_kind']}" if r.get("record_kind") else ""
            extra = r.get("ui_route") or r.get("table_name") or ""
            extra_str = f"  [{extra}]" if extra else ""
            print(f"  - ({r.get('link_type')}) [{r.get('record_type')}{rk}] {r.get('title')}{extra_str}")
        if not full and len(linked_pages) > len(shown_p):
            print(f"  … +{len(linked_pages) - len(shown_p)} more (pass --full)")

    if specs:
        print(f"\nSpecifications ({len(specs)}):")
        for sp in specs[:5]:
            print(f"  - {sp.get('title') or sp.get('path') or sp.get('id')}")

    if len(matches) > 1:
        print(f"\nOther Matches ({len(matches) - 1}):")
        for m in matches[1:limit]:
            mk = f"/{m['kind']}" if m.get("kind") else ""
            extra = m.get("table_name") or m.get("route") or m.get("permalink") or ""
            extra_str = f"  [{extra}]" if extra else ""
            print(f"  - [{m.get('type')}{mk} | {m.get('status')}] {m.get('title')}{extra_str}  ({m.get('id')})")
# endregion


def _task_flags(sub: argparse.ArgumentParser, *, title_required: bool = False) -> None:
    """Flags of the commands that create or bind a task: `create`, `register`, `switch`."""
    if not title_required:
        sub.add_argument("--work", help="Existing task code (e.g. AGNT-101) or UUID to link/activate")
    sub.add_argument("--title", required=title_required, help="New task title")
    sub.add_argument("--type", default="task", choices=("task", "idea", "experiment", "project", "epic"))
    sub.add_argument("--kind", choices=TASK_KINDS, help=f"Task kind, required for a new task: {', '.join(TASK_KINDS)}")
    sub.add_argument("--parent", help="Active Epic or Project code (e.g. AGNT-1) or UUID")
    sub.add_argument("--state", default="active", choices=WORK_STATES)
    sub.add_argument("--who", help="Agent identity (e.g. agent/agy, agent/claude, agent/codex)")
    sub.add_argument("--assignee", help="Explicit assignee name")
    sub.add_argument("--assignee-type", choices=("agent", "human", "unassigned"))
    sub.add_argument("--harness", help="Harness code (agy, cc, cx, hermes, openclaw)")
    sub.add_argument("--outcome", choices=TASK_OUTCOMES)
    sub.add_argument("--outcome-summary")
    sub.add_argument("--waiting-on")
    sub.add_argument("--confidence", type=float)
    sub.add_argument("--confidence-reason")
    sub.add_argument("--evidence", default="")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="statusline task", description="Manage Linked Data (d26) tasks, session links, and file links.")
    p.add_argument("--api", help="LD API base URL (default: LD_API, else the gppu configuration)")
    p.add_argument("--json", action="store_true", help="Output raw JSON")
    p.add_argument("--state-dir", help="Directory of task_state.json (default: LD_TASK_STATE_DIR, else the user cache)")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("projects", aliases=["containers"], help="List active Projects and Epics").set_defaults(func=cmd_projects)

    s = sub.add_parser("search", help="Search existing tasks in d26")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--include-proposed", action="store_true")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("session", help="Inspect a session's linked tasks and files")
    s.add_argument("session", help="Session UUID (2001...) or harness UID/conversation ID")
    s.set_defaults(func=cmd_session)

    s = sub.add_parser("create", help="Create an active Task and link it to this session")
    _task_flags(s, title_required=True)
    s.add_argument("--session", help="Session UUID or conversation UID")
    s.add_argument("--theme")
    s.add_argument("--category", action="append")
    s.set_defaults(func=cmd_create)

    s = sub.add_parser("update", help="Update or finalize a task (ruling, state, assignee, parent, evidence)")
    s.add_argument("work_id")
    s.add_argument("--who", help="Agent identity (e.g. agent/agy, agent/claude, agent/codex)")
    s.add_argument("--ruling", choices=("approve", "complete", "block", "unblock", "abandon", "supersede", "archive", "reject"))
    s.add_argument("--state", help="Workflow state (planned, active, blocked, suspended, completed, abandoned, superseded)")
    s.add_argument("--status", choices=("new", "active", "archived", "rejected"))
    s.add_argument("--parent")
    s.add_argument("--title")
    s.add_argument("--kind", choices=TASK_KINDS)
    s.add_argument("--assignee")
    s.add_argument("--assignee-type", choices=("agent", "human", "unassigned"))
    s.add_argument("--harness")
    s.add_argument("--outcome", choices=TASK_OUTCOMES)
    for flag in ("--outcome-summary", "--waiting-on", "--confidence-reason", "--evidence", "--blocker-reason", "--superseded-by", "--why"):
        s.add_argument(flag)
    s.add_argument("--confidence", type=float)
    s.add_argument("--session", help="Optional session UUID or conversation UID to sync current_work_id")
    s.set_defaults(func=cmd_update)

    s = sub.add_parser("link", help="Create, approve, reject, or reassign a session/message->work link")
    s.add_argument("--link-id", help="Existing sessions.links UUID to update")
    s.add_argument("--session", help="Session UUID or conversation UID")
    s.add_argument("--message", help="Message UUID (2002...) to pin exact start/end turn")
    s.add_argument("--work", help="Target work code (e.g. AGNT-101) or UUID")
    s.add_argument("--to", help="Reassign target work code or UUID")
    s.add_argument("--ruling", choices=("approve", "reject"))
    s.add_argument("--who")
    s.add_argument("--evidence", default="")
    s.add_argument("--done", action="append", help="Completed deliverable bullet (repeatable)")
    s.add_argument("--why")
    s.set_defaults(func=cmd_link)

    s = sub.add_parser(
        "handoff",
        help="Hand an Alex-requested task to Alex ONLY for genuine human decisions/approvals (NEVER internal agent work, self-inflicted fixes, deploy coordination, or gratuitous validation)",
    )
    s.add_argument("work_id", help="Alex-requested Task UUID needing a genuine human decision/action")
    s.add_argument("--to", default="Alex", help="Human assignee name (default: Alex; NEVER assign internal agent work to Alex)")
    s.add_argument("--waiting-on", required=True, help="Exact human decision, approval, or physical step required from Alex (not routine validation)")
    s.add_argument("--summary", required=True, help="Summary of what the agent built and handed off")
    s.add_argument("--parent", help="Optional Epic/Project UUID")
    s.add_argument("--session", help="Session UUID or conversation UID to refresh My Queue sort")
    s.add_argument("--message", help="Message UUID (2002...) where handoff occurred")
    s.add_argument("--who")
    s.add_argument("--evidence", default="")
    s.set_defaults(func=cmd_handoff)

    for name, help_ in (("register", "Ensure session is registered, link or create active task, and sync hook cache"),
                        ("switch", "Pause/complete previous session task and switch to another task atomically")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--session", required=True, help="Session UUID or harness conversation UID")
        s.add_argument("--cwd", help="Session working directory for stub registration")
        _task_flags(s)
        if name == "switch":
            s.add_argument("--prev-work", help="Previous task UUID (defaults to the session's cached current task)")
            s.add_argument("--prev-state", default="suspended", choices=("", *WORK_STATES))
            s.add_argument("--prev-outcome", default="paused", choices=("", *TASK_OUTCOMES))
            s.add_argument("--prev-summary", help="1-sentence outcome summary for previous task")
        s.set_defaults(func=cmd_switch if name == "switch" else cmd_register)

    s = sub.add_parser("ignore", help="Mark a session as intentionally untracked (quick Q&A) in hook cache")
    s.add_argument("--session", required=True, help="Session UUID or harness conversation UID")
    s.add_argument("--harness")
    s.add_argument("--who")
    s.add_argument("--reason", default="quick question")
    s.set_defaults(func=cmd_ignore)

    s = sub.add_parser("file", help="Attach changed or referenced files to a task and/or session")
    s.add_argument("--work", help="Work UUID")
    s.add_argument("--session", help="Session UUID or conversation UID")
    s.add_argument("--path", action="append", required=True, help="File path (repeatable)")
    s.add_argument("--changed", action="store_true", default=True)
    s.add_argument("--host")
    s.add_argument("--who")
    s.add_argument("--evidence", default="")
    s.set_defaults(func=cmd_file)

    s = sub.add_parser("file-link", help="Approve, reject, or reassign an unverified file link")
    s.add_argument("link_id")
    s.add_argument("--ruling", choices=("approve", "reject"))
    s.add_argument("--to", help="Reassign target work or session UUID")
    s.add_argument("--changed", type=lambda v: v.lower() in ("1", "true", "yes"))
    s.add_argument("--who")
    s.add_argument("--why")
    s.set_defaults(func=cmd_file_link)

    s = sub.add_parser("merge", help="Merge a duplicate task into another task")
    s.add_argument("work_id", help="Source work code (e.g. AGNT-101) or UUID")
    s.add_argument("--into", required=True, help="Target work code (e.g. AGNT-42) or UUID")
    s.add_argument("--who")
    s.add_argument("--why")
    s.set_defaults(func=cmd_merge)

    s = sub.add_parser("classify", help="Trigger immediate Dagster classification for a session")
    s.add_argument("session")
    s.add_argument("--no-force", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_classify)

    s = sub.add_parser("roadmap", help="View or update a PM agent's persisted priority roadmap in d26 (AGENT-624)")
    s.add_argument("--agent", help="PM agent slug (e.g. ld-pm, infra-pm, iot-pm); omit to list all")
    s.add_argument("--set-file", help="Path to JSON roadmap payload for PUT /ld/v1/pm/roadmap")
    s.add_argument("--set-tier", type=int, help="Upsert a single priority tier rank (e.g. 1..8)")
    s.add_argument("--tier", help="Explicit tier label (default: P<rank> or Other)")
    s.add_argument("--label", help="Tier title/label when using --set-tier")
    s.add_argument("--work", help="Comma-separated work codes or UUIDs for --set-tier (e.g. FIN-234,LD-602)")
    s.add_argument("--status", default="active", help="Tier status (active, planned, completed, paused)")
    s.add_argument("--other", action="store_true", help="Mark tier as 'Other' (agent-owned remediation)")
    s.add_argument("--notes", help="Optional notes for --set-tier")
    s.add_argument("--who", help="Caller identity updating the roadmap")
    s.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output raw JSON")
    s.set_defaults(func=cmd_roadmap)

    s = sub.add_parser("get", aliases=["show"], help="Instant task lookup by code (e.g. LD-609, FIN-234) or UUID")
    s.add_argument("work_id", help="Readable task code (e.g. LD-609, FIN-234, AGENT-624) or UUID")
    s.add_argument("--full", action="store_true", help="Show full description and all linked records")
    s.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output raw JSON")
    s.set_defaults(func=cmd_get)

    s = sub.add_parser("next", help="Show top priority roadmap / active queue for a PM or dev agent")
    s.add_argument("--agent", help="Agent slug (e.g. ld-pm, ld-dev, infra-pm); auto-detected if omitted")
    s.add_argument("--limit", type=int, default=15, help="Maximum items to display (default: 15)")
    s.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output raw JSON")
    s.set_defaults(func=cmd_next)

    s = sub.add_parser("messages", help="Fetch recent messages of the current (or specified) session")
    s.add_argument("--session", help="Session UUID (2001...) or harness conversation UID (auto-detected if omitted)")
    s.add_argument("--limit", type=int, default=20, help="Number of messages to return (default: 20)")
    s.add_argument("--offset", type=int, help="Explicit message offset from start")
    s.add_argument("--from-start", action="store_true", help="Read from the beginning instead of the most recent messages")
    s.add_argument("--kind", help="Comma-separated message kinds filter (e.g. user,assistant)")
    s.add_argument("--q", help="Substring search query within session messages")
    s.add_argument("--full", action="store_true", help="Print full message content without truncation")
    s.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output raw JSON")
    s.set_defaults(func=cmd_messages)

    s = sub.add_parser("entity", help="Look up a canonical Named Entity and its linked tasks, bugs, and pages")
    s.add_argument("query", help="Named Entity name, table (e.g. fs.locations), route (#fs-locations), or UUID")
    s.add_argument("--types", help="Optional comma-separated entity type filter (default: all)")
    s.add_argument("--limit", type=int, default=10, help="Maximum search matches to consider (default: 10)")
    s.add_argument("--full", action="store_true", help="Print full description and all linked records")
    s.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output raw JSON")
    s.set_defaults(func=cmd_entity)
    return p


def resolve_api(flag: str | None) -> str:
    api = (flag or _api_base() or "").strip().rstrip("/")
    if not api:
        raise LdError("no Linked Data API: pass --api, set LD_API, or configure ld_api in gppu")
    return api


def main(argv: list[str]) -> None:
    args = build_parser().parse_args(argv)
    if args.state_dir:
        os.environ["LD_TASK_STATE_DIR"] = args.state_dir
    try:
        if args.cmd != "ignore":
            args.api = resolve_api(args.api)
        getattr(args, "func", cmd_overview)(args)
    except LdError as exc:
        print(f"statusline task: {exc}", file=sys.stderr)
        sys.exit(1)
