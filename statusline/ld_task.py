"""Linked Data task state for the status line: the session's explicit current_work, or none between tasks."""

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
AGENT_IDLE = "○ idle"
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


def _normalize_work(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    wid = str(raw.get("id") or raw.get("work_id") or "").strip()
    title = str(raw.get("title") or raw.get("display_name") or raw.get("work_title") or "").strip()
    path = str(raw.get("path") or raw.get("work_path") or title).strip()
    if not wid and not title and not path:
        return None
    return {
        "id": wid,
        "title": title,
        "path": path or title or wid,
        "work_state": str(raw.get("work_state") or raw.get("status") or "").strip().lower(),
        "kind": str(raw.get("kind") or raw.get("work_kind") or "").strip().lower(),
        "link_status": str(raw.get("link_status") or "active").strip().lower() or "active",
        "assignee": str(raw.get("assignee") or "").strip(),
        "assignee_type": str(raw.get("assignee_type") or "").strip().lower(),
        "waiting_on": str(raw.get("waiting_on") or "").strip(),
        "blocker_reason": str(raw.get("blocker_reason") or "").strip(),
        "axes": raw.get("axes") or [],
        "theme": str(raw.get("theme") or "").strip(),
        "priority": raw.get("priority"),
        "total_sessions": int(raw.get("total_sessions") or 0),
        "changed_files": int(raw.get("changed_files") or 0),
        "total_files": int(raw.get("total_files") or 0),
        "child_count": int(raw.get("child_count") or 0),
        "link_updated": raw.get("link_updated") or "",
        "link_created": raw.get("link_created") or "",
        "work_updated": raw.get("work_updated") or raw.get("updated") or "",
    }


def _cached_agent_slug(session_id: str, known_sid: str | None = None) -> str:
    """The persistent agent owning this session, from the local `agents_cache.json` only (no network)."""
    try:
        items = json.loads((_state_file().parent / "agents_cache.json").read_text(encoding="utf-8-sig")).get("items") or []
    except (OSError, ValueError, AttributeError):
        return ""
    targets = {s.strip().lower() for s in (session_id, known_sid) if s and s.strip()}
    keys = ("active_session_uid", "canonical_session_uid", "active_session_id", "canonical_session_id")
    for agent in items:
        if not isinstance(agent, dict) or not agent.get("slug") or agent.get("enabled") is False:
            continue
        if agent.get("status") in ("archived", "retired", "deleted", "rejected"):
            continue
        if targets & {str(agent[k]).strip().lower() for k in keys if agent.get(k)}:
            return str(agent["slug"])
    return ""


def _eligible_linked_tasks(raw_tasks: list[Any], *, agent_slug: str = "") -> list[dict[str, Any]]:
    """Open, verified (`link_status == "active"`) linked tasks, a persistent agent's own only, best first:
    by work state, then by the newest of link and work updates."""
    slug = agent_slug.strip().lower()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_tasks:
        norm = _normalize_work(item)
        if not norm or not _is_open_task(norm) or not _is_verified_link(norm):
            continue
        if slug and str(norm.get("assignee") or "").strip().lower() != slug:
            continue
        if norm["id"]:
            if norm["id"] in seen:
                continue
            seen.add(norm["id"])
        out.append(norm)

    def key(t: dict[str, Any]) -> tuple[int, float, float]:
        link_ts = max(_parse_ts(t.get("link_updated")), _parse_ts(t.get("link_created")))
        work_ts = _parse_ts(t.get("work_updated"))
        return (_WORK_STATE_RANK.get(t["work_state"], 5), -max(link_ts, work_ts), -link_ts)

    return sorted(out, key=key)


def _split_task_path(task: dict[str, Any]) -> tuple[str, str, str]:
    """Return (epic, project, title) from a task dict."""
    raw_path = str(task.get("path") or task.get("work_path") or task.get("title") or "").strip()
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
    raw_path = str(task.get("path") or task.get("work_path") or task.get("title") or "").strip()
    if not raw_path:
        return ""
    parts = [p.strip() for p in raw_path.split(" > ") if p.strip()]
    if len(parts) >= 2:
        return parts[0]
    return parts[0][:24] if parts else ""


def _read_explicit_current_task(
    entry: dict[str, Any], *, agent_slug: str = ""
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The session's explicit open `current_work` or `active_work_id`, and its other open linked tasks.

    Without one the session is between tasks: a task linked earlier never stands in for it.
    """
    eff_slug = str(agent_slug or entry.get("agent_slug") or "").strip()
    by_id: dict[str, dict[str, Any]] = {}
    for seq in (entry.get("assigned_tasks") or [], entry.get("tasks") or []):
        for item in seq:
            norm = _normalize_work(item)
            if norm and norm.get("id"):
                by_id[norm["id"]] = norm

    selected: dict[str, Any] | None = None
    cw = _normalize_work(entry.get("current_work"))
    if cw is not None:
        if _is_open_task(cw):
            # Merge any richer fields from by_id without overriding current_work values.
            cached_peer = by_id.get(cw["id"]) if cw.get("id") else None
            if cached_peer:
                merged = dict(cached_peer)
                for k, v in cw.items():
                    if v not in (None, "", []):
                        merged[k] = v
                selected = merged
            else:
                selected = cw
    else:
        active_id = str(entry.get("active_work_id") or "").strip()
        if active_id:
            found = by_id.get(active_id)
            if found and _is_open_task(found) and _is_verified_link(found):
                selected = found

    if selected is None:
        return None, []
    eligible = _eligible_linked_tasks(entry.get("tasks") or [], agent_slug=eff_slug)

    siblings: list[dict[str, Any]] = []
    sel_id = str(selected.get("id") or "")
    seen: set[str] = {sel_id} if sel_id else set()
    for raw_id in entry.get("active_work_ids") or []:
        wid = str(raw_id or "").strip()
        if not wid or wid in seen:
            continue
        sib = by_id.get(wid)
        if sib and _is_open_task(sib) and _is_verified_link(sib):
            siblings.append(sib)
            seen.add(wid)
    for sib in eligible:
        if sib["id"] in seen:
            continue
        siblings.append(sib)
        if sib["id"]:
            seen.add(sib["id"])

    return selected, siblings


def _format_selected(
    selected: dict[str, Any] | None,
    extra: int,
    siblings: list[dict[str, Any]] | None = None,
    *,
    agent_slug: str = "",
    detailed: bool = False,
) -> dict[str, Any]:
    slug = str(agent_slug or "").strip()
    if not selected:
        return {"agent_slug": slug} if slug else {}
    epic = _extract_epic(selected)
    raw_kind = str(selected.get("kind") or "").strip().lower()
    kind_icon = KIND_ICONS.get(raw_kind, "")
    assignee = str(selected.get("assignee") or "").strip()
    assignee_type = str(selected.get("assignee_type") or "").strip().lower()
    if not detailed:
        if not epic and not raw_kind:
            return {"agent_slug": slug} if slug else {}
        out: dict[str, Any] = {"epic": epic, "kind": raw_kind, "kind_icon": kind_icon, "extra": extra}
        if slug:
            out["agent_slug"] = slug
            if assignee and assignee.lower() != slug.lower():
                out["assignee"] = assignee
                out["assignee_type"] = assignee_type
        return out

    path_epic, project, title = _split_task_path(selected)
    if not epic and not title and not raw_kind:
        return {"agent_slug": slug} if slug else {}
    sib_titles = [
        str(s.get("title") or s.get("display_name") or _extract_epic(s) or "").strip()
        for s in (siblings or [])
        if isinstance(s, dict)
    ]
    sib_titles = [t for t in sib_titles if t]
    out = {
        "id": str(selected.get("id") or "").strip(),
        "epic": epic,
        "path_epic": path_epic,
        "project": project,
        "title": title,
        "kind": raw_kind,
        "kind_icon": kind_icon,
        "work_state": str(selected.get("work_state") or "").strip().lower(),
        "assignee": assignee,
        "assignee_type": assignee_type,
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
    if slug:
        out["agent_slug"] = slug
    return out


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


def _fetch_from_api_result(
    session_id: str,
    *,
    known_sid: str | None = None,
    agent_slug: str = "",
    detailed: bool = False,
    hydrate_selected: bool = False,
) -> tuple[bool, dict[str, Any]]:
    api = _api_base()
    if not api:
        return False, {}
    import urllib.error
    import urllib.parse
    deadline = time.monotonic() + API_BUDGET_SECONDS
    try:
        # .. `/pm/sessions/{ref}/files` resolves a harness UID or a d26 id itself and answers the canonical row;
        # .. the cached `known_sid` is asked only when d26 does not know `session_id` (404).
        files_res = None
        for ref in dict.fromkeys(r for r in (session_id, str(known_sid or "").strip()) if r):
            left = deadline - time.monotonic()
            if left <= 0.15:
                break
            try:
                files_res = _api_get(f"{api}/pm/sessions/{urllib.parse.quote(ref)}/files", timeout=min(PROBE_TIMEOUT, left))
                break
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
        if files_res is None:
            return True, _format_selected(None, 0, agent_slug=agent_slug or _cached_agent_slug(session_id, known_sid))
        sess_obj = files_res.get("session") if isinstance(files_res.get("session"), dict) else {}
        eff_slug = str(
            files_res.get("agent_slug") or sess_obj.get("agent_slug") or agent_slug
            or _cached_agent_slug(session_id, known_sid) or ""
        ).strip()

        selected: dict[str, Any] | None = None
        cw = _normalize_work(files_res.get("current_work"))
        if cw is not None:
            if _is_open_task(cw):
                selected = cw
        else:
            cw_id = str(files_res.get("current_work_id") or "").strip()
            if cw_id:
                raw_items = files_res.get("work_items") or []
                matched = next(
                    (w for w in raw_items if isinstance(w, dict) and str(w.get("work_id") or w.get("id") or "") == cw_id),
                    None,
                )
                if matched is not None:
                    norm = _normalize_work(matched)
                    if norm and not norm.get("work_state"):
                        left = deadline - time.monotonic()
                        if left > 0.15:
                            det = _fetch_work_detail(cw_id, timeout=min(PROBE_TIMEOUT, left))
                            if det:
                                for k, v in det.items():
                                    if v not in (None, "", []):
                                        norm[k] = v
                    if norm and _is_open_task(norm):
                        selected = norm
                else:
                    left = deadline - time.monotonic()
                    if left > 0.15:
                        det = _fetch_work_detail(cw_id, timeout=min(PROBE_TIMEOUT, left))
                        norm_det = _normalize_work(det)
                        if norm_det and _is_open_task(norm_det):
                            selected = norm_det

        left = deadline - time.monotonic()
        if selected and hydrate_selected and selected.get("id") and left > 0.15:
            detail = _fetch_work_detail(str(selected["id"]), timeout=min(PROBE_TIMEOUT, left))
            if str(detail.get("work_state") or "").strip().lower() in CLOSED_STATES:
                selected = None
            else:
                selected = {**selected, **{k: v for k, v in detail.items() if v not in (None, "", [])}}
        siblings = [
            w for w in _eligible_linked_tasks(files_res.get("work_items") or [], agent_slug=eff_slug)
            if w.get("id") != selected.get("id")
        ] if selected else []
        return True, _format_selected(selected, len(siblings), siblings, agent_slug=eff_slug, detailed=detailed)
    except Exception:
        return False, {}


def _fetch_from_api(
    session_id: str,
    *,
    known_sid: str | None = None,
    agent_slug: str = "",
    detailed: bool = False,
    hydrate_selected: bool = False,
) -> dict[str, Any]:
    _, data = _fetch_from_api_result(
        session_id,
        known_sid=known_sid,
        agent_slug=agent_slug,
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


def _agent_state(slug: str, entry: Any) -> str:
    """What a persistent agent without a current task shows: its active tasks, else idle with its planned ones.

    Counted from the hook's `assigned_tasks` while fresh, else from d26; never one of the tasks named as the current one."""
    if (isinstance(entry, dict) and isinstance(entry.get("assigned_tasks"), list) and entry.get("agent_slug") == slug
            and time.time() - _parse_ts(entry.get("assigned_tasks_checked_at") or entry.get("last_checked_at")) <= LD_WORK_TTL):
        states = [str(t.get("work_state") or "").lower() for t in entry["assigned_tasks"] if _is_open_task(t)]
    else:
        def _load() -> list[str] | None:
            from urllib.parse import urlencode
            try:
                res = _api_get(f"{_api_base()}/pm/work?" + urlencode({"assignee": slug, "status": "active", "limit": 200}))
                return [str(w.get("work_state") or "").lower() for w in res["items"]
                        if w.get("type") not in ("epic", "project") and _is_open_task(w)]
            except Exception as exc:  # .. declared recovery: the row says the count is unknown, not that there is no work
                print(f"statusline: tasks of {slug}: {type(exc).__name__}: {exc}", file=sys.stderr)
                return None

        states = cached(f"ld_agent_states:{slug}", LD_WORK_TTL, _load)
        if states is None:
            return "○ no task bound"
    active = sum(s in ("active", "in_progress") for s in states)
    queued = states.count("planned")
    return f"{active} active" if active else f"{AGENT_IDLE} ({queued} queued)" if queued else AGENT_IDLE


def ld_task_stats(session_id: str, ttl: float = LD_TTL, *, hydrate: bool = False) -> dict[str, Any]:
    """The session's explicit current Linked Data task and its persistent agent; `agent_state` for an agent without one."""
    if not session_id:
        return {}
    entry = (_read_state().get("sessions") or {}).get(session_id)
    out = _session_task(session_id, entry, ttl, hydrate)
    if out.get("agent_slug") and not out.get("epic") and not out.get("title"):
        out = {**out, "agent_state": _agent_state(out["agent_slug"], entry)}
    return out


def _session_task(session_id: str, entry: Any, ttl: float, hydrate: bool) -> dict[str, Any]:
    state_path = _state_file()
    if isinstance(entry, dict):
        known_sid = str(entry.get("session_id") or "").strip() or None
        agent_slug = str(entry.get("agent_slug") or _cached_agent_slug(session_id, known_sid) or "").strip()
        if entry.get("ignored") and not agent_slug:
            return {"ignored": True} if hydrate else {}
        selected, siblings = _read_explicit_current_task(entry, agent_slug=agent_slug)
        stale = _is_entry_stale(entry, state_path)

        detail: dict[str, Any] = {}
        invalidated = False
        if not stale and hydrate and selected and selected.get("id"):
            detail = _fetch_work_detail(str(selected["id"]))
            invalidated = _detail_invalidates_selected(selected, detail)

        if stale or invalidated:
            mode = "h" if hydrate else "s"
            if invalidated:
                ok, fresh = _fetch_from_api_result(
                    session_id,
                    known_sid=known_sid,
                    agent_slug=agent_slug,
                    detailed=hydrate,
                    hydrate_selected=hydrate,
                )
            else:
                def _load_live() -> dict[str, Any]:
                    ok_i, data_i = _fetch_from_api_result(
                        session_id,
                        known_sid=known_sid,
                        agent_slug=agent_slug,
                        detailed=hydrate,
                        hydrate_selected=hydrate,
                    )
                    return {"ok": ok_i, "data": data_i}

                env = cached(f"ld_task_live:{session_id}:{mode}", LD_WORK_TTL, _load_live)
                ok = bool(isinstance(env, dict) and env.get("ok"))
                fresh = env.get("data") if isinstance(env, dict) and isinstance(env.get("data"), dict) else {}
            if ok:
                # .. a task chosen here moments ago may not have reached d26 yet: the hook's 15-second window
                cw_ts = _parse_ts(entry.get("current_work_updated_at"))
                if (not fresh.get("epic") and not fresh.get("title") and selected is not None and not invalidated
                        and (entry.get("current_work") or entry.get("active_work_id"))
                        and 0 < cw_ts and (time.time() - cw_ts) <= 15.0):
                    fresh = _format_selected(selected, len(siblings), siblings, agent_slug=agent_slug, detailed=hydrate)
                if agent_slug and not fresh.get("agent_slug"):
                    fresh = {**fresh, "agent_slug": agent_slug}
                return fresh
            if invalidated and str(detail.get("work_state") or "").strip().lower() in CLOSED_STATES:
                return _format_selected(None, 0, [], agent_slug=agent_slug, detailed=hydrate)

        if not selected:
            return _format_selected(None, 0, [], agent_slug=agent_slug, detailed=hydrate)
        merged = dict(selected)
        if detail:
            for k, v in detail.items():
                if v not in (None, "", []):
                    merged[k] = v
        return _format_selected(merged, len(siblings), siblings, agent_slug=agent_slug, detailed=hydrate)

    mode = "h" if hydrate else "s"
    return cached(
        f"ld_task:{session_id}:{mode}",
        ttl,
        lambda: _fetch_from_api(session_id, detailed=hydrate, hydrate_selected=hydrate),
    )
