"""Linked Data task state for the status line: Epic and task kind from hook cache with API fallback."""

import json
import os
import sys
import urllib.parse
import urllib.request

from gppu import Env, Warn
from gppu.gppu import Path

from statusline.cache import cached
from statusline.templates import KIND_ICONS

LD_TTL = 15
PROBE_TIMEOUT = 0.8
CLOSED_STATES = frozenset({"completed", "abandoned", "superseded"})


def _state_file():
    override = os.environ.get("LD_TASK_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser() / "task_state.json"
    if sys.platform == "win32":
        return Path("C:/.cache/d26-session-hooks/task_state.json")
    return Env.home / ".cache" / "d26-session-hooks" / "task_state.json"


def _read_state():
    path = _state_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        Warn("unreadable ld task state", path, e)
        return {}


def _extract_epic(task):
    raw_path = str(task.get("path") or task.get("title") or "").strip()
    if not raw_path:
        return ""
    parts = [p.strip() for p in raw_path.split(" > ") if p.strip()]
    if len(parts) >= 2:
        return parts[0]
    return parts[0][:20] if parts else ""


def _select_open_task(entry):
    tasks = entry.get("tasks") or []
    open_tasks = [
        t for t in tasks
        if isinstance(t, dict) and str(t.get("work_state") or "").lower() not in CLOSED_STATES
    ]
    active_ids = {str(i) for i in (entry.get("active_work_ids") or []) if i}
    if active_ids:
        narrowed = [t for t in open_tasks if str(t.get("id") or "") in active_ids]
        if narrowed:
            open_tasks = narrowed
    if not open_tasks:
        return None, 0
    active_id = str(entry.get("active_work_id") or "").strip()
    selected = next((t for t in open_tasks if str(t.get("id") or "") == active_id), open_tasks[0])
    return selected, max(0, len(open_tasks) - 1)


def _api_get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch_from_api(session_id):
    api = (os.environ.get("LD_API") or "https://api.karel.in/ld/v1").rstrip("/")
    try:
        sess_res = _api_get(f"{api}/sessions?q={urllib.parse.quote(session_id)}&limit=5")
        items = sess_res.get("items") or sess_res.get("sessions") or []
        match = next(
            (
                it for it in items
                if str(it.get("uid") or (it.get("meta") or {}).get("uid") or it.get("id") or "") == session_id
            ),
            None,
        )
        if not match or not match.get("id"):
            return {}
        sid = str(match["id"])
        files_res = _api_get(f"{api}/pm/sessions/{urllib.parse.quote(sid)}/files")
        raw_items = [
            w for w in (files_res.get("work_items") or [])
            if w.get("work_id") and str(w.get("link_status") or "") not in ("rejected", "deleted")
        ]
        hydrated = []
        for item in raw_items[:5]:
            wid = str(item["work_id"])
            wdet = _api_get(f"{api}/pm/work/{urllib.parse.quote(wid)}").get("work") or {}
            hydrated.append({
                "id": wid,
                "title": wdet.get("display_name") or item.get("work_title") or wid,
                "path": wdet.get("path") or wdet.get("display_name") or item.get("work_title") or "",
                "work_state": wdet.get("work_state") or "active",
                "kind": wdet.get("kind") or "",
            })
        return _format_selected(*_select_open_task({"tasks": hydrated}))
    except Exception:
        return {}


def _format_selected(selected, extra):
    if not selected:
        return {}
    epic = _extract_epic(selected)
    raw_kind = str(selected.get("kind") or "").strip().lower()
    kind_icon = KIND_ICONS.get(raw_kind, "")
    if not epic and not raw_kind:
        return {}
    return {"epic": epic, "kind": raw_kind, "kind_icon": kind_icon, "extra": extra}


def ld_task_stats(session_id, ttl=LD_TTL):
    """Return active Linked Data epic, task kind, and parallel sibling count for this session."""
    if not session_id:
        return {}
    sessions = _read_state().get("sessions") or {}
    entry = sessions.get(session_id)
    if isinstance(entry, dict):
        if entry.get("ignored"):
            return {}
        return _format_selected(*_select_open_task(entry))
    return cached(f"ld_task:{session_id}", ttl, lambda: _fetch_from_api(session_id))
