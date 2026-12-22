"""Linked Data task state for the status line: hook cache with priority ranking and TTL-cached API refresh."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from statusline.cache import cached
from statusline.templates import KIND_ICONS

LD_TTL = 15.0
LD_WORK_TTL = 30.0
LD_API_CACHE_TTL = 300.0
PROBE_TIMEOUT = 0.6
API_BUDGET_SECONDS = 1.5
CLOSED_STATES = frozenset({
    "completed",
    "abandoned",
    "superseded",
    "done",
    "closed",
    "archived",
    "cancelled",
    "rejected",
    "deleted",
})
_EXCLUDED_LINK_STATUSES = frozenset({"rejected", "deleted", "archived", "superseded"})
_LINK_STATUS_RANK = {"active": 0, "new": 1}
_WORK_STATE_RANK = {
    "in_progress": 0,
    "active": 1,
    "blocked": 2,
    "planned": 3,
    "suspended": 4,
    "paused": 4,
}
_CONFIG_API_KEYS = (
    "ld_api",
    "management/harness/task_hook/api",
    "management/harness/session_export/api",
    "gppufs/api",
)


def _lazy_glob(key: str) -> Any:
    """Lazily read a gppu global config key only when env and TTL cache are cold."""
    from gppu import glob as _gppu_glob
    return _gppu_glob(key)


glob = _lazy_glob


def _resolve_api_from_gppu() -> str:
    for key in _CONFIG_API_KEYS:
        try:
            val = glob(key)
        except Exception:
            val = None
        if isinstance(val, str) and val.strip():
            return val.strip().rstrip("/")
    return ""


def _api_base() -> str:
    """Resolve the Linked Data API base URL from LD_API env, 300s TTL cache, or lazy gppu.glob."""
    env_url = os.environ.get("LD_API", "").strip()
    if env_url:
        return env_url.rstrip("/")
    if glob is not _lazy_glob:
        return _resolve_api_from_gppu()
    return str(cached("ld_api_url", LD_API_CACHE_TTL, _resolve_api_from_gppu) or "")


def _state_file() -> Path:
    override = os.environ.get("LD_TASK_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser() / "task_state.json"
    if sys.platform == "win32":
        return Path("C:/.cache/d26-session-hooks/task_state.json")
    return Path.home() / ".cache" / "d26-session-hooks" / "task_state.json"


def _read_state() -> dict[str, Any]:
    path = _state_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        print(f"statusline: unreadable ld task state {path}: {e}", file=sys.stderr)
        return {}


def _parse_ts(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    raw = str(val).strip()
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        pass
    norm = raw.replace(" ", "T")
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    elif re.search(r"[+-]\d{2}$", norm):
        norm = norm + ":00"
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _is_open_task(task: Any) -> bool:
    if not isinstance(task, dict):
        return False
    link_status = str(task.get("link_status") or "active").strip().lower()
    if link_status in _EXCLUDED_LINK_STATUSES:
        return False
    state = str(task.get("work_state") or "").strip().lower()
    return bool(state) and state not in CLOSED_STATES


def _is_verified_link(task: dict[str, Any]) -> bool:
    return str(task.get("link_status") or "active").strip().lower() == "active"


def _task_recency(task: dict[str, Any]) -> tuple[float, float]:
    link_ts = max(_parse_ts(task.get("link_updated")), _parse_ts(task.get("link_created")))
    work_ts = _parse_ts(task.get("work_updated"))
    return max(link_ts, work_ts), link_ts


def _task_rank_key(task: dict[str, Any]) -> tuple[int, int, float, float]:
    link_status = str(task.get("link_status") or "active").strip().lower()
    work_state = str(task.get("work_state") or "active").strip().lower()
    rec_max, link_ts = _task_recency(task)
    return (
        _LINK_STATUS_RANK.get(link_status, 2),
        _WORK_STATE_RANK.get(work_state, 5),
        -rec_max,
        -link_ts,
    )


def _rank_open_tasks(tasks: list[Any]) -> list[dict[str, Any]]:
    open_tasks = [t for t in tasks if _is_open_task(t)]
    return sorted(open_tasks, key=_task_rank_key)


def _split_task_path(task: dict[str, Any]) -> tuple[str, str, str]:
    """Return (epic, project, title) from a task dict."""
    raw_path = str(task.get("path") or task.get("title") or "").strip()
    raw_title = str(task.get("title") or task.get("display_name") or "").strip()
    if not raw_path:
        return "", "", raw_title
    parts = [p.strip() for p in raw_path.split(" > ") if p.strip()]
    if len(parts) >= 3:
        return parts[0], " › ".join(parts[1:-1]), raw_title or parts[-1]
    if len(parts) == 2:
        return parts[0], "", raw_title or parts[1]
    return "", "", raw_title or parts[0]


def _extract_epic(task: dict[str, Any]) -> str:
    raw_path = str(task.get("path") or task.get("title") or "").strip()
    if not raw_path:
        return ""
    parts = [p.strip() for p in raw_path.split(" > ") if p.strip()]
    if len(parts) >= 2:
        return parts[0]
    return parts[0][:24] if parts else ""


def _select_open_tasks(entry: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    ranked_all = _rank_open_tasks(entry.get("tasks") or [])
    if not ranked_all:
        return None, []
    active_ids = {str(i) for i in (entry.get("active_work_ids") or []) if i}
    open_tasks = ranked_all
    if active_ids:
        narrowed = [t for t in ranked_all if str(t.get("id") or "") in active_ids]
        if narrowed and (_is_verified_link(narrowed[0]) or not _is_verified_link(ranked_all[0])):
            open_tasks = narrowed
    active_id = str(entry.get("active_work_id") or "").strip()
    selected = next(
        (t for t in open_tasks if str(t.get("id") or "") == active_id and _is_verified_link(t)),
        None,
    )
    if selected is None:
        selected = open_tasks[0]
    siblings = [t for t in open_tasks if t is not selected]
    return selected, siblings


def _select_open_task(entry: dict[str, Any]) -> tuple[dict[str, Any] | None, int]:
    selected, siblings = _select_open_tasks(entry)
    return selected, len(siblings)


def _format_selected(
    selected: dict[str, Any] | None,
    extra: int,
    siblings: list[dict[str, Any]] | None = None,
    *,
    detailed: bool = False,
) -> dict[str, Any]:
    if not selected:
        return {}
    epic = _extract_epic(selected)
    raw_kind = str(selected.get("kind") or "").strip().lower()
    kind_icon = KIND_ICONS.get(raw_kind, "")
    if not detailed:
        if not epic and not raw_kind:
            return {}
        return {"epic": epic, "kind": raw_kind, "kind_icon": kind_icon, "extra": extra}

    path_epic, project, title = _split_task_path(selected)
    if not epic and not title and not raw_kind:
        return {}
    sib_titles = [
        str(s.get("title") or s.get("display_name") or _extract_epic(s) or "").strip()
        for s in (siblings or [])
        if isinstance(s, dict)
    ]
    sib_titles = [t for t in sib_titles if t]
    return {
        "id": str(selected.get("id") or "").strip(),
        "epic": epic,
        "path_epic": path_epic,
        "project": project,
        "title": title,
        "kind": raw_kind,
        "kind_icon": kind_icon,
        "work_state": str(selected.get("work_state") or "").strip().lower(),
        "assignee": str(selected.get("assignee") or "").strip(),
        "assignee_type": str(selected.get("assignee_type") or "").strip().lower(),
        "waiting_on": str(selected.get("waiting_on") or "").strip(),
        "blocker_reason": str(selected.get("blocker_reason") or "").strip(),
        "axes": selected.get("axes") or [],
        "theme": str(selected.get("theme") or "").strip(),
        "priority": selected.get("priority"),
        "total_sessions": int(selected.get("total_sessions") or 0),
        "changed_files": int(selected.get("changed_files") or 0),
        "total_files": int(selected.get("total_files") or 0),
        "child_count": int(selected.get("child_count") or 0),
        "extra": extra,
        "siblings": sib_titles,
    }


def _api_get(url: str, timeout: float = PROBE_TIMEOUT) -> dict[str, Any]:
    import urllib.request
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _fetch_work_detail(work_id: str, timeout: float = PROBE_TIMEOUT) -> dict[str, Any]:
    if not work_id:
        return {}
    api = _api_base()
    if not api:
        return {}

    def _load() -> dict[str, Any]:
        import urllib.parse
        try:
            res = _api_get(f"{api}/pm/work/{urllib.parse.quote(work_id)}", timeout=timeout)
            w = res.get("work") if isinstance(res, dict) else None
            if not isinstance(w, dict):
                return {}
            return {
                "id": work_id,
                "title": w.get("display_name") or "",
                "path": w.get("path") or w.get("display_name") or "",
                "kind": w.get("kind") or "",
                "work_state": w.get("work_state") or "",
                "assignee": w.get("assignee") or "",
                "assignee_type": w.get("assignee_type") or "",
                "waiting_on": w.get("waiting_on") or "",
                "blocker_reason": w.get("blocker_reason") or "",
                "axes": w.get("axes") or [],
                "theme": w.get("theme") or "",
                "priority": w.get("priority"),
                "total_sessions": w.get("total_sessions") or 0,
                "changed_files": w.get("changed_files") or 0,
                "total_files": w.get("total_files") or 0,
                "child_count": w.get("child_count") or 0,
            }
        except Exception:
            return {}

    return cached(f"ld_work:{work_id}", LD_WORK_TTL, _load)


def _item_to_task(
    item: dict[str, Any],
    *,
    api: str,
    deadline: float,
) -> dict[str, Any]:
    wid = str(item["work_id"])
    title = item.get("work_title") or wid
    path = item.get("work_path") or ""
    work_state = item.get("work_state") or ""
    kind = item.get("work_kind") or ""
    assignee = item.get("assignee") or ""
    assignee_type = item.get("assignee_type") or ""
    waiting_on = item.get("waiting_on") or ""
    blocker_reason = item.get("blocker_reason") or ""
    work_updated = item.get("work_updated") or ""
    axes: list[Any] = []
    theme = ""
    priority = None
    total_sessions = 0
    changed_files = 0
    total_files = 0
    child_count = 0

    # Only fall back to /pm/work/{wid} when an older API omits inline work_state or work_path.
    if not work_state or not path:
        left = deadline - time.monotonic()
        if left > 0.15:
            import urllib.parse
            try:
                wdet = _api_get(
                    f"{api}/pm/work/{urllib.parse.quote(wid)}",
                    timeout=min(PROBE_TIMEOUT, max(0.2, left)),
                ).get("work") or {}
                if wdet:
                    title = wdet.get("display_name") or title
                    path = wdet.get("path") or wdet.get("display_name") or path or title
                    work_state = wdet.get("work_state") or wdet.get("status") or work_state or "active"
                    kind = wdet.get("kind") or kind
                    assignee = wdet.get("assignee") or assignee
                    assignee_type = wdet.get("assignee_type") or assignee_type
                    waiting_on = wdet.get("waiting_on") or waiting_on
                    blocker_reason = wdet.get("blocker_reason") or blocker_reason
                    work_updated = wdet.get("updated") or work_updated
                    axes = wdet.get("axes") or []
                    theme = wdet.get("theme") or ""
                    priority = wdet.get("priority")
                    total_sessions = wdet.get("total_sessions") or 0
                    changed_files = wdet.get("changed_files") or 0
                    total_files = wdet.get("total_files") or 0
                    child_count = wdet.get("child_count") or 0
            except Exception:
                pass

    return {
        "id": wid,
        "title": title,
        "path": path or title,
        "work_state": work_state,
        "kind": kind,
        "link_status": item.get("link_status") or "active",
        "link_created": item.get("link_created") or "",
        "link_updated": item.get("link_updated") or "",
        "work_updated": work_updated,
        "assignee": assignee,
        "assignee_type": assignee_type,
        "waiting_on": waiting_on,
        "blocker_reason": blocker_reason,
        "axes": axes,
        "theme": theme,
        "priority": priority,
        "total_sessions": total_sessions,
        "changed_files": changed_files,
        "total_files": total_files,
        "child_count": child_count,
    }


def _fetch_from_api_result(
    session_id: str,
    *,
    known_sid: str | None = None,
    detailed: bool = False,
    hydrate_selected: bool = False,
) -> tuple[bool, dict[str, Any]]:
    api = _api_base()
    if not api:
        return False, {}
    import urllib.parse
    deadline = time.monotonic() + API_BUDGET_SECONDS
    try:
        sid = str(known_sid or "").strip()
        if not sid:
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
                return True, {}
            sid = str(match["id"])

        rem = deadline - time.monotonic()
        if rem <= 0.15:
            return False, {}
        files_res = _api_get(f"{api}/pm/sessions/{urllib.parse.quote(sid)}/files", timeout=min(PROBE_TIMEOUT, rem))
        raw_items = [
            w for w in (files_res.get("work_items") or [])
            if w.get("work_id") and str(w.get("link_status") or "active").strip().lower() not in _EXCLUDED_LINK_STATUSES
        ]

        needs_remote = [w for w in raw_items if not w.get("work_state") or not w.get("work_path")]
        if len(needs_remote) <= 1:
            hydrated = [_item_to_task(w, api=api, deadline=deadline) for w in raw_items]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(5, len(needs_remote))) as ex:
                hydrated = list(ex.map(lambda w: _item_to_task(w, api=api, deadline=deadline), raw_items))

        if raw_items and needs_remote and not any(t.get("work_state") for t in hydrated):
            return False, {}

        selected, siblings = _select_open_tasks({"tasks": hydrated})
        if selected and hydrate_selected and selected.get("id"):
            left = deadline - time.monotonic()
            if left > 0.15:
                detail = _fetch_work_detail(str(selected["id"]), timeout=min(PROBE_TIMEOUT, left))
                if detail:
                    merged = dict(selected)
                    for k, v in detail.items():
                        if v not in (None, "", []):
                            merged[k] = v
                    selected = merged
        return True, _format_selected(selected, len(siblings), siblings, detailed=detailed)
    except Exception:
        return False, {}


def _fetch_from_api(
    session_id: str,
    *,
    known_sid: str | None = None,
    detailed: bool = False,
    hydrate_selected: bool = False,
) -> dict[str, Any]:
    _, data = _fetch_from_api_result(
        session_id,
        known_sid=known_sid,
        detailed=detailed,
        hydrate_selected=hydrate_selected,
    )
    return data


def _is_entry_stale(entry: dict[str, Any], state_path: Path) -> bool:
    checked = _parse_ts(entry.get("last_checked_at")) or _parse_ts(entry.get("updated_at"))
    if checked > 0:
        return (time.time() - checked) > LD_WORK_TTL
    try:
        if state_path.is_file():
            return (time.time() - state_path.stat().st_mtime) > LD_WORK_TTL
    except OSError:
        pass
    return False


def _detail_invalidates_selected(selected: dict[str, Any], detail: dict[str, Any]) -> bool:
    if not detail:
        return False
    live_state = str(detail.get("work_state") or "").strip().lower()
    if live_state in CLOSED_STATES:
        return True
    cached_assignee = str(selected.get("assignee") or "").strip().lower()
    live_assignee = str(detail.get("assignee") or "").strip().lower()
    if cached_assignee and live_assignee and cached_assignee != live_assignee:
        return True
    return False


def ld_task_stats(session_id: str, ttl: float = LD_TTL, *, hydrate: bool = False) -> dict[str, Any]:
    """Return active Linked Data task metadata and parallel sibling count for this session."""
    if not session_id:
        return {}
    state_path = _state_file()
    sessions = _read_state().get("sessions") or {}
    entry = sessions.get(session_id)
    if isinstance(entry, dict):
        if entry.get("ignored"):
            return {"ignored": True} if hydrate else {}
        selected, siblings = _select_open_tasks(entry)
        stale = _is_entry_stale(entry, state_path)
        unverified = bool(selected and not _is_verified_link(selected))
        known_sid = str(entry.get("session_id") or "").strip() or None

        detail: dict[str, Any] = {}
        invalidated = False
        if not stale and hydrate and selected and selected.get("id"):
            detail = _fetch_work_detail(str(selected["id"]))
            invalidated = _detail_invalidates_selected(selected, detail)

        if stale or unverified or invalidated:
            mode = "h" if hydrate else "s"
            if invalidated:
                ok, fresh = _fetch_from_api_result(
                    session_id,
                    known_sid=known_sid,
                    detailed=hydrate,
                    hydrate_selected=hydrate,
                )
            else:
                def _load_live() -> dict[str, Any]:
                    ok_i, data_i = _fetch_from_api_result(
                        session_id,
                        known_sid=known_sid,
                        detailed=hydrate,
                        hydrate_selected=hydrate,
                    )
                    return {"ok": ok_i, "data": data_i}

                env = cached(f"ld_task_live:{session_id}:{mode}", LD_WORK_TTL, _load_live)
                ok = bool(isinstance(env, dict) and env.get("ok"))
                fresh = env.get("data") if isinstance(env, dict) and isinstance(env.get("data"), dict) else {}
            if ok:
                return fresh
            if invalidated and str(detail.get("work_state") or "").strip().lower() in CLOSED_STATES:
                remaining = [t for t in (entry.get("tasks") or []) if isinstance(t, dict) and t.get("id") != selected.get("id")]
                selected, siblings = _select_open_tasks({**entry, "tasks": remaining, "active_work_id": ""})
                detail = {}

        if not selected:
            return {}
        merged = dict(selected)
        if detail:
            for k, v in detail.items():
                if v not in (None, "", []):
                    merged[k] = v
        return _format_selected(merged, len(siblings), siblings, detailed=hydrate)

    mode = "h" if hydrate else "s"
    return cached(
        f"ld_task:{session_id}:{mode}",
        ttl,
        lambda: _fetch_from_api(session_id, detailed=hydrate, hydrate_selected=hydrate),
    )
