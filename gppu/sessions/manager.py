"""Shared SessionManager domain operations, FastAPI router, and HTTP API client (`gppu.sessions.manager`).

Single shared codebase used by:
- `d26` API (`register_session_manager_routes(app, connect)` or standalone `build_session_manager_app(dsn)`)
- `tui` SessionManager (`RAN/Hosts/tui/session_manager.py`, `session_finder.py`, `session_repro.py`),
  combining local `.jsonl` operations from `gppu.sessions` with `D26SessionManagerClient` against `d26`.

All DB helpers accept any DB-API 2.0 connection (`psycopg` or `psycopg2`) and never commit internally so
callers control transaction boundaries cleanly.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..core import Flags, INACTIVE, STATUS_FLAGS_MASK, Shard, ShardUUID, Status
from .registry import HARNESS_ALIASES, is_retired_session_title, normalize_harness

DEFAULT_D26_API_URL = "https://api.karel.in/ld/v1"
DEFAULT_ROUTE_PREFIX = "/api/sessions/manager"

SHARD_SESSIONS_LINKS = Shard.SESSIONS_LINKS
HUMAN_ACTOR = "human:alex"
ZONE = "America/Los_Angeles"

FLAG_DELETED = int(Flags.DELETED)
FLAG_HIDDEN = int(Flags.HIDDEN)
FLAG_ARCHIVED = int(Flags.ARCHIVED)
INACTIVE_MASK = int(INACTIVE)                  # 20: deleted | archived (operational lookups keep hidden/system effect=Full)
CLEAR_STATUS_MASK = ~int(STATUS_FLAGS_MASK)    # clears deleted | hidden | archived while preserving orthogonal bits (ro)

_WORK_TYPE_ORDER: dict[str, int] = {
    "task": 0,
    "project": 1,
    "epic": 2,
}

_VERIFIED_APPEND_SQL = """
jsonb_set(
    coalesce({col}, '{{}}'::jsonb),
    '{{verified}}',
    CASE
        WHEN jsonb_typeof({col}->'verified') = 'array'
        THEN ({col}->'verified') || %s::jsonb
        WHEN jsonb_typeof({col}->'verified') = 'object'
        THEN jsonb_build_array({col}->'verified') || %s::jsonb
        ELSE %s::jsonb
    END,
    true
)
"""


def _now_la_iso() -> str:
    return datetime.now(ZoneInfo(ZONE)).isoformat(timespec="seconds")


def _validate_uuid(val: str, label: str) -> str:
    raw = str(val or "").strip()
    try:
        return str(uuid.UUID(raw))
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"invalid {label} UUID: {val!r}") from exc


def _row_to_dict(row: Any, columns: Sequence[str]) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    return dict(zip(columns, row))


def _exec_rows(con: Any, query: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    with con.cursor() as cur:
        cur.execute(query, params)
        cols = [d[0] for d in (cur.description or ())]
        return [_row_to_dict(r, cols) for r in cur.fetchall()]


def _exec_one(con: Any, query: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
    with con.cursor() as cur:
        cur.execute(query, params)
        row = cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in (cur.description or ())]
        return _row_to_dict(row, cols)


def _iso_or_none(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    text = str(val).strip()
    return text or None


def _folder_label(cwd: str | None) -> str:
    raw = str(cwd or "").strip()
    if not raw:
        return "(no cwd)"
    norm = raw.replace("\\", "/").rstrip("/")
    return norm or "/"


def work_ancestry(work_by_id: Mapping[str, Mapping[str, Any]], work_id: str | None) -> dict[str, str | None]:
    """Resolve `(epic, project, task, work_chain)` by walking `ld.work.parent_id` upward."""
    if not work_id or work_id not in work_by_id:
        return {
            "epic_id": None,
            "epic_name": None,
            "project_id": None,
            "project_name": None,
            "task_id": None,
            "task_name": None,
            "work_chain": "",
        }
    chain_nodes: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    cur = work_by_id.get(work_id)
    while cur is not None and str(cur["id"]) not in seen:
        seen.add(str(cur["id"]))
        chain_nodes.append(cur)
        pid = cur.get("parent_id")
        cur = work_by_id.get(str(pid)) if pid else None
    chain_nodes.reverse()

    epic_id = epic_name = project_id = project_name = task_id = task_name = None
    for node in chain_nodes:
        wtype = str(node.get("type") or "")
        nid = str(node["id"])
        nname = str(node.get("name") or nid)
        if wtype == "epic" and epic_id is None:
            epic_id, epic_name = nid, nname
        elif wtype == "project" and project_id is None:
            project_id, project_name = nid, nname
        elif wtype == "task":
            task_id, task_name = nid, nname
    return {
        "epic_id": epic_id,
        "epic_name": epic_name,
        "project_id": project_id,
        "project_name": project_name,
        "task_id": task_id,
        "task_name": task_name,
        "work_chain": " > ".join(str(n.get("name")) for n in chain_nodes if n.get("name")),
    }


def format_work_label(
    *,
    epic_name: str | None = None,
    project_name: str | None = None,
    task_name: str | None = None,
) -> str:
    """Format a compact `Project / Task` (or Project / Task / Epic) label for session tables."""
    if project_name and task_name and task_name != project_name:
        return f"{project_name} / {task_name}"
    return project_name or task_name or epic_name or ""


def load_work_map(con: Any) -> dict[str, dict[str, Any]]:
    """Load non-deleted `ld.work` records keyed by UUID string."""
    rows = _exec_rows(
        con,
        """
        SELECT id::text AS id,
               type,
               status,
               coalesce(flags, 0) AS flags,
               parent_id::text AS parent_id,
               coalesce(meta->>'display_name', data->>'title', title, id::text) AS name,
               coalesce(updated, created) AS updated
        FROM ONLY ld.work
        WHERE (coalesce(flags, 0) & %s) = 0
        """,
        (FLAG_DELETED,),
    )
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        wid = str(r["id"])
        out[wid] = {
            "id": wid,
            "type": str(r.get("type") or "task"),
            "status": str(r.get("status") or ""),
            "flags": int(r.get("flags") or 0),
            "parent_id": str(r["parent_id"]) if r.get("parent_id") else None,
            "name": str(r.get("name") or wid),
            "updated": _iso_or_none(r.get("updated")),
        }
    return out


def load_session_work_links(con: Any, session_ids: Sequence[str] | None = None) -> dict[str, tuple[str, str]]:
    """Return `{session_id: (work_id, status)}` choosing the strongest operationally active `sessions.links` row per session.

    Excludes `deleted | archived` (`INACTIVE_MASK = 20`), keeping `new` (`hidden`, `effect = Full`).
    """
    if session_ids is not None:
        if not session_ids:
            return {}
        rows = _exec_rows(
            con,
            """
            SELECT DISTINCT ON (l.from_id)
                   l.from_id::text AS from_id,
                   l.to_id::text AS to_id,
                   coalesce(l.status, '') AS status
            FROM ONLY sessions.links l
            WHERE l.from_id = ANY(%s::uuid[])
              AND l.type = 'link'
              AND (coalesce(l.flags, 0) & %s) = 0
              AND coalesce(l.status, '') <> 'rejected'
            ORDER BY l.from_id,
                     (l.status = 'active') DESC,
                     (l.meta->'verified' IS NOT NULL) DESC,
                     l.updated DESC NULLS LAST
            """,
            (list(session_ids), INACTIVE_MASK),
        )
    else:
        rows = _exec_rows(
            con,
            """
            SELECT DISTINCT ON (l.from_id)
                   l.from_id::text AS from_id,
                   l.to_id::text AS to_id,
                   coalesce(l.status, '') AS status
            FROM ONLY sessions.links l
            WHERE l.type = 'link'
              AND (coalesce(l.flags, 0) & %s) = 0
              AND coalesce(l.status, '') <> 'rejected'
            ORDER BY l.from_id,
                     (l.status = 'active') DESC,
                     (l.meta->'verified' IS NOT NULL) DESC,
                     l.updated DESC NULLS LAST
            """,
            (INACTIVE_MASK,),
        )
    return {str(r["from_id"]): (str(r["to_id"]), str(r["status"])) for r in rows}


def load_work_by_uid(con: Any) -> dict[str, dict[str, Any]]:
    """Return `{uid_lower: {epic_*, project_*, task_*, work_chain, work_label}}` from `d26`."""
    work_by_id = load_work_map(con)
    rows = _exec_rows(
        con,
        """
        SELECT DISTINCT ON (lower(s.meta->>'uid'))
               lower(s.meta->>'uid') AS uid,
               l.to_id::text AS work_id
        FROM ONLY sessions.sessions s
        JOIN ONLY sessions.links l
          ON l.from_id = s.id
         AND l.type = 'link'
         AND (coalesce(l.flags, 0) & %s) = 0
         AND coalesce(l.status, '') <> 'rejected'
        WHERE (coalesce(s.flags, 0) & %s) = 0
          AND s.meta->>'uid' IS NOT NULL
        ORDER BY lower(s.meta->>'uid'),
                 (l.status = 'active') DESC,
                 (l.meta->'verified' IS NOT NULL) DESC,
                 l.updated DESC NULLS LAST
        """,
        (INACTIVE_MASK, FLAG_DELETED),
    )
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        uid_low = str(r.get("uid") or "").strip().lower()
        if not uid_low:
            continue
        anc = work_ancestry(work_by_id, str(r["work_id"]))
        lbl = format_work_label(
            epic_name=anc["epic_name"],
            project_name=anc["project_name"],
            task_name=anc["task_name"],
        )
        if lbl or anc["work_chain"]:
            out[uid_low] = {**anc, "work_label": lbl or anc["work_chain"]}
    return out


def _harness_filter_values(harness: str) -> tuple[bool, list[str]]:
    """Return `(is_unknown, raw_lower_spellings)` matching a harness filter against raw DB values."""
    raw = str(harness or "").strip().lower()
    if raw == "unknown":
        return True, ["unknown"]
    norm = normalize_harness(raw) or raw
    spellings = {raw, norm}
    for alias, target in HARNESS_ALIASES.items():
        if target == norm:
            spellings.add(alias.lower())
    return False, sorted(spellings)


def _matching_work_ids(work_by_id: Mapping[str, Mapping[str, Any]], query: str) -> list[str]:
    """Return every `ld.work.id` whose own name or ancestor Epic/Project/Task chain matches `query`."""
    needle = query.strip().casefold()
    if not needle:
        return []
    matched: list[str] = []
    for wid, w in work_by_id.items():
        anc = work_ancestry(work_by_id, wid)
        hay = f"{w.get('name') or ''} {anc['work_chain']}".casefold()
        if needle in hay:
            matched.append(wid)
    return matched


def list_sessions_with_work(
    con: Any,
    *,
    q: str | None = None,
    harness: str | None = None,
    host: str | None = None,
    status: str = "active",
    linked_only: bool = False,
    include_subagents: bool = False,
    limit: int = 1000,
    offset: int = 0,
) -> dict[str, Any]:
    """List sessions from `d26` enriched with Epic / Project / Task ancestry and link counts."""
    work_by_id = load_work_map(con)

    conds: list[str] = ["NULLIF(trim(s.meta->>'uid'), '') IS NOT NULL"]
    params: list[Any] = []
    if not include_subagents:
        conds.append("s.parent_id IS NULL")

    norm_status = str(status or "active").strip().lower()
    if norm_status == "active":
        conds.append("(coalesce(s.flags, 0) & %s) = 0 AND coalesce(s.status, '') NOT IN ('archived', 'deleted', 'rejected')")
        params.append(INACTIVE_MASK)
    elif norm_status == "archived":
        conds.append("(coalesce(s.flags, 0) & %s) = 0 AND (s.status = 'archived' OR (coalesce(s.flags, 0) & %s) <> 0)")
        params.extend([FLAG_DELETED, FLAG_ARCHIVED])
    elif norm_status == "all":
        conds.append("(coalesce(s.flags, 0) & %s) = 0")
        params.append(FLAG_DELETED)
    else:
        conds.append("s.status = %s AND (coalesce(s.flags, 0) & %s) = 0")
        params.extend([norm_status, FLAG_DELETED])

    if harness and harness != "all":
        is_unknown, spellings = _harness_filter_values(harness)
        if is_unknown:
            conds.append(
                "(coalesce(NULLIF(trim(s.meta->>'harness'), ''), NULLIF(trim(s.kind), '')) IS NULL "
                "OR lower(coalesce(NULLIF(trim(s.meta->>'harness'), ''), NULLIF(trim(s.kind), ''))) = 'unknown')"
            )
        else:
            conds.append("lower(coalesce(NULLIF(trim(s.meta->>'harness'), ''), NULLIF(trim(s.kind), ''), '')) = ANY(%s::text[])")
            params.append(spellings)
    if host and host != "all":
        conds.append("lower(coalesce(s.data->>'host', s.meta->>'host', '')) = lower(%s)")
        params.append(host)
    if linked_only:
        conds.append(
            "EXISTS (SELECT 1 FROM ONLY sessions.links l "
            "WHERE l.from_id = s.id AND l.type = 'link' "
            "AND (coalesce(l.flags, 0) & %s) = 0 AND coalesce(l.status, '') <> 'rejected')"
        )
        params.append(INACTIVE_MASK)
    if q and q.strip():
        like = f"%{q.strip()}%"
        work_hits = _matching_work_ids(work_by_id, q)
        if work_hits:
            conds.append(
                "(coalesce(s.meta->>'display_name', s.data->>'title', s.data->>'topic', '') ILIKE %s "
                "OR coalesce(s.meta->>'uid', '') ILIKE %s "
                "OR coalesce(s.data->>'cwd', '') ILIKE %s "
                "OR coalesce(s.data->>'host', s.meta->>'host', '') ILIKE %s "
                "OR EXISTS ("
                "SELECT 1 FROM ONLY sessions.links l "
                "WHERE l.from_id = s.id AND l.type = 'link' "
                "AND (coalesce(l.flags, 0) & %s) = 0 AND coalesce(l.status, '') <> 'rejected' "
                "AND l.to_id = ANY(%s::uuid[])))"
            )
            params.extend([like, like, like, like, INACTIVE_MASK, work_hits])
        else:
            conds.append(
                "(coalesce(s.meta->>'display_name', s.data->>'title', s.data->>'topic', '') ILIKE %s "
                "OR coalesce(s.meta->>'uid', '') ILIKE %s "
                "OR coalesce(s.data->>'cwd', '') ILIKE %s "
                "OR coalesce(s.data->>'host', s.meta->>'host', '') ILIKE %s)"
            )
            params.extend([like, like, like, like])

    where_sql = " AND ".join(conds)

    total_row = _exec_one(con, f"SELECT count(*)::int AS c FROM ONLY sessions.sessions s WHERE {where_sql}", params)
    total = int((total_row or {}).get("c") or 0)

    facet_rows = _exec_rows(
        con,
        f"""
        SELECT DISTINCT
               coalesce(NULLIF(trim(s.meta->>'harness'), ''), NULLIF(trim(s.kind), ''), 'unknown') AS harness,
               lower(coalesce(NULLIF(trim(s.data->>'host'), ''), NULLIF(trim(s.meta->>'host'), ''), '')) AS host
        FROM ONLY sessions.sessions s
        WHERE {where_sql}
        """,
        params,
    )
    hosts_seen: set[str] = set()
    harnesses_seen: set[str] = set()
    for fr in facet_rows:
        h_val = str(fr.get("host") or "").strip().lower()
        if h_val:
            hosts_seen.add(h_val)
        nh = normalize_harness(str(fr.get("harness") or "")) or str(fr.get("harness") or "unknown")
        harnesses_seen.add(nh)

    safe_offset = max(0, int(offset))
    safe_limit = max(0, int(limit))
    limit_sql = " LIMIT %s OFFSET %s" if safe_limit > 0 else (" OFFSET %s" if safe_offset > 0 else "")
    query_params = [*params, safe_limit, safe_offset] if safe_limit > 0 else ([*params, safe_offset] if safe_offset > 0 else params)

    rows = _exec_rows(
        con,
        f"""
        SELECT s.id::text AS id,
               coalesce(NULLIF(trim(s.meta->>'harness'), ''), NULLIF(trim(s.kind), ''), 'unknown') AS harness,
               s.meta->>'uid' AS uid,
               coalesce(s.data->>'host', s.meta->>'host') AS host,
               s.data->>'cwd' AS cwd,
               coalesce(s.meta->>'display_name', s.data->>'title', s.data->>'topic', s.meta->>'uid') AS title,
               s.data->>'topic' AS topic,
               CASE WHEN (s.data->>'turns') ~ '^[0-9]+$' THEN (s.data->>'turns')::int ELSE 0 END AS turns,
               CASE
                   WHEN (s.data->>'messages') ~ '^[0-9]+$' THEN (s.data->>'messages')::int
                   WHEN (s.data->>'stored_messages') ~ '^[0-9]+$' THEN (s.data->>'stored_messages')::int
                   ELSE 0
               END AS messages,
               coalesce(s.status, '') AS status,
               coalesce(s.flags, 0) AS flags,
               lower(s.span) AS span_start,
               upper(s.span) AS span_end,
               s.data->'models' AS models
        FROM ONLY sessions.sessions s
        WHERE {where_sql}
        ORDER BY upper(s.span) DESC NULLS LAST, s.updated DESC NULLS LAST, s.id ASC
        {limit_sql}
        """,
        query_params,
    )

    page_ids = [str(r["id"]) for r in rows]
    link_by_session = load_session_work_links(con, page_ids)
    link_counts: dict[str, tuple[int, int]] = {}
    if page_ids:
        link_counts_rows = _exec_rows(
            con,
            """
            SELECT from_id::text AS from_id,
                   count(*) FILTER (WHERE status = 'active' AND (coalesce(flags, 0) & %s) = 0)::int AS approved_links,
                   count(*) FILTER (WHERE status = 'new' AND (coalesce(flags, 0) & %s) = 0)::int AS proposed_links
            FROM ONLY sessions.links
            WHERE type = 'link' AND from_id = ANY(%s::uuid[])
            GROUP BY from_id
            """,
            (INACTIVE_MASK, INACTIVE_MASK, page_ids),
        )
        link_counts = {
            str(r["from_id"]): (int(r["approved_links"] or 0), int(r["proposed_links"] or 0))
            for r in link_counts_rows
        }

    items: list[dict[str, Any]] = []
    for r in rows:
        sid = str(r["id"])
        uid = str(r.get("uid") or "").strip()
        if not uid:
            continue
        norm_h = normalize_harness(str(r.get("harness") or "")) or str(r.get("harness") or "unknown")
        host_val = str(r.get("host") or "").strip()
        cwd_val = str(r.get("cwd") or "").strip()
        folder = _folder_label(cwd_val)
        title = str(r.get("title") or uid).strip()
        topic = str(r.get("topic") or "").strip()

        link_info = link_by_session.get(sid)
        work_id = link_info[0] if link_info else None
        work_link_status = link_info[1] if link_info else None
        anc = work_ancestry(work_by_id, work_id)
        work_label = format_work_label(
            epic_name=anc["epic_name"],
            project_name=anc["project_name"],
            task_name=anc["task_name"],
        )
        approved_cnt, proposed_cnt = link_counts.get(sid, (0, 0))
        models_raw = r.get("models")
        models = [str(m) for m in models_raw if m] if isinstance(models_raw, list) else []

        items.append({
            "id": sid,
            "key": f"{norm_h}:{uid.lower()}:{sid}",
            "harness": norm_h,
            "uid": uid,
            "host": host_val,
            "cwd": cwd_val,
            "folder": folder,
            "title": title,
            "topic": topic,
            "turns": int(r.get("turns") or 0),
            "messages": int(r.get("messages") or 0),
            "status": str(r.get("status") or ""),
            "flags": int(r.get("flags") or 0),
            "span_start": _iso_or_none(r.get("span_start")),
            "span_end": _iso_or_none(r.get("span_end")),
            "models": models,
            "work_id": work_id,
            "work_link_status": work_link_status,
            "epic_id": anc["epic_id"],
            "epic_name": anc["epic_name"],
            "project_id": anc["project_id"],
            "project_name": anc["project_name"],
            "task_id": anc["task_id"],
            "task_name": anc["task_name"],
            "work_chain": anc["work_chain"],
            "work_label": work_label,
            "approved_links": approved_cnt,
            "proposed_links": proposed_cnt,
            "source": "d26",
            "search_blob": " ".join(
                part
                for part in (norm_h, uid, host_val, cwd_val, title, topic, anc["work_chain"], work_label)
                if part
            ).casefold(),
        })

    return {
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
        "work_by_id": work_by_id,
        "hosts": sorted(hosts_seen, key=str.casefold),
        "harnesses": sorted(harnesses_seen, key=str.casefold),
        "items": items,
    }


def list_session_messages(
    con: Any,
    session_id: str,
    *,
    kind: str | None = None,
    q: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """List ordered transcript messages from `sessions.messages` for one `session_id`."""
    sid = _validate_uuid(session_id, "session_id")
    exists = _exec_one(
        con,
        "SELECT id::text AS id FROM ONLY sessions.sessions WHERE id = %s::uuid",
        (sid,),
    )
    if exists is None:
        raise LookupError(f"session {sid} not found")

    conds = ["m.parent_id = %s::uuid"]
    params: list[Any] = [sid]
    if kind and kind.strip():
        kinds = [k.strip() for k in kind.split(",") if k.strip()]
        if kinds:
            conds.append("m.kind = ANY(%s::text[])")
            params.append(kinds)
    if q and q.strip():
        like = f"%{q.strip()}%"
        conds.append("(coalesce(m.title, '') ILIKE %s OR m.data::text ILIKE %s)")
        params.extend([like, like])

    where_sql = " AND ".join(conds)
    safe_limit = max(1, min(2000, int(limit)))
    safe_offset = max(0, int(offset))

    total_row = _exec_one(con, f"SELECT count(*)::int AS c FROM ONLY sessions.messages m WHERE {where_sql}", params)
    rows = _exec_rows(
        con,
        f"""
        SELECT m.id::text AS id,
               m.kind,
               m.ts,
               m.title,
               m.meta->>'line' AS line,
               m.data,
               m.meta
        FROM ONLY sessions.messages m
        WHERE {where_sql}
        ORDER BY CASE WHEN (m.meta->>'line') ~ '^[0-9]+$' THEN (m.meta->>'line')::int ELSE 0 END ASC,
                 m.ts ASC NULLS LAST, m.id ASC
        LIMIT %s OFFSET %s
        """,
        [*params, safe_limit, safe_offset],
    )
    kind_rows = _exec_rows(
        con,
        "SELECT coalesce(kind, 'message') AS kind, count(*)::int AS c FROM ONLY sessions.messages WHERE parent_id = %s::uuid GROUP BY 1",
        (sid,),
    )
    kind_counts = {str(r["kind"]): int(r["c"] or 0) for r in kind_rows}
    items = [
        {
            "id": str(r["id"]),
            "kind": str(r.get("kind") or "message"),
            "ts": _iso_or_none(r.get("ts")),
            "line": r.get("line"),
            "title": str(r.get("title") or ""),
            "data": r.get("data") if isinstance(r.get("data"), Mapping) else {},
            "meta": r.get("meta") if isinstance(r.get("meta"), Mapping) else {},
        }
        for r in rows
    ]
    return {
        "session_id": sid,
        "total": int((total_row or {}).get("c") or 0),
        "limit": safe_limit,
        "offset": safe_offset,
        "kind_counts": kind_counts,
        "items": items,
    }


def list_work_choices_for_session(con: Any, uid_or_id: str) -> dict[str, Any]:
    """Return `{session_id, choices}` of linked + open tasks/projects/epics from `d26` for a session UID or UUID."""
    needle = str(uid_or_id or "").strip()
    session_id: str | None = None
    if needle:
        srow = _exec_one(
            con,
            """
            SELECT id::text AS id
            FROM ONLY sessions.sessions
            WHERE (lower(meta->>'uid') = lower(%s) OR id::text = lower(%s))
              AND (coalesce(flags, 0) & %s) = 0
            ORDER BY updated DESC NULLS LAST
            LIMIT 1
            """,
            (needle, needle, FLAG_DELETED),
        )
        session_id = str(srow["id"]) if srow else None

    work_by_id = load_work_map(con)
    linked: dict[str, str] = {}
    if session_id:
        lrows = _exec_rows(
            con,
            """
            SELECT to_id::text AS to_id, coalesce(status, 'active') AS status
            FROM ONLY sessions.links
            WHERE from_id = %s::uuid
              AND type = 'link'
              AND (coalesce(flags, 0) & %s) = 0
              AND coalesce(status, '') <> 'rejected'
            """,
            (session_id, INACTIVE_MASK),
        )
        for lr in lrows:
            tid = str(lr["to_id"])
            if tid in work_by_id:
                linked[tid] = str(lr["status"])

    def _chain(wid: str) -> str:
        anc = work_ancestry(work_by_id, wid)
        return anc["work_chain"] or work_by_id[wid]["name"]

    choices: list[dict[str, str]] = [
        {"id": wid, "chain": _chain(wid), "status": f"linked:{st}"}
        for wid, st in linked.items()
    ]
    open_work = [
        w
        for w in work_by_id.values()
        if w["id"] not in linked
        and w["type"] in _WORK_TYPE_ORDER
        and not (w["flags"] & INACTIVE_MASK)
        and w["status"] not in ("deleted", "rejected", "archived")
    ]
    # Group by type (task -> project -> epic), newest updated first within each type, then alphabetical.
    for wtype in ("task", "project", "epic"):
        bucket = sorted((w for w in open_work if w["type"] == wtype), key=lambda w: w["name"].casefold())
        bucket.sort(key=lambda w: w.get("updated") or "", reverse=True)
        for w in bucket:
            choices.append({
                "id": w["id"],
                "chain": _chain(w["id"]),
                "status": f"{w['type']}:{w['status'] or 'open'}",
            })
    return {"session_id": session_id, "choices": choices}


def link_session_to_work(
    con: Any,
    session_id: str,
    work_id: str,
    *,
    by: str = HUMAN_ACTOR,
    why: str = "",
) -> dict[str, Any]:
    """Approve or create an active verified `sessions.links` row connecting `session_id` to `work_id`."""
    sid = _validate_uuid(session_id, "session_id")
    wid = _validate_uuid(work_id, "work_id")
    if _exec_one(con, "SELECT id::text AS id FROM ONLY sessions.sessions WHERE id = %s::uuid", (sid,)) is None:
        raise LookupError(f"session {sid} not found")
    if _exec_one(con, "SELECT id::text AS id FROM ONLY ld.work WHERE id = %s::uuid", (wid,)) is None:
        raise LookupError(f"work item {wid} not found")

    approval: dict[str, str] = {"by": by, "state": "approved", "at": _now_la_iso()}
    if why.strip():
        approval["why"] = why.strip()
    meta_json = json.dumps({"verified": [approval]}, ensure_ascii=False)
    append_json = json.dumps([approval], ensure_ascii=False)
    link_id = str(ShardUUID.create(SHARD_SESSIONS_LINKS))
    clear_mask = CLEAR_STATUS_MASK
    verified_sql = _VERIFIED_APPEND_SQL.format(col="sessions.links.meta")

    row = _exec_one(
        con,
        f"""
        INSERT INTO sessions.links (id, type, status, flags, from_id, to_id, data, meta)
        VALUES (%s::uuid, 'link', 'active', 0, %s::uuid, %s::uuid, '{{}}'::jsonb, %s::jsonb)
        ON CONFLICT (from_id, to_id, type)
            WHERE from_id IS NOT NULL AND to_id IS NOT NULL AND type IS NOT NULL
        DO UPDATE SET
            status = 'active',
            flags = (coalesce(sessions.links.flags, 0)::int & %s)::smallint,
            meta = {verified_sql},
            updated = now()
        RETURNING id::text AS id, status, flags, from_id::text AS from_id, to_id::text AS to_id
        """,
        (link_id, sid, wid, meta_json, clear_mask, append_json, append_json, append_json),
    )
    if row is None:
        raise RuntimeError(f"failed to link session {sid} to work {wid}")
    return dict(row)


def list_pending_session_proposals(con: Any, *, limit: int = 200, offset: int = 0) -> dict[str, Any]:
    """List pending (`status = 'new'`, `flags = hidden`) session-to-work link proposals in `d26`."""
    work_by_id = load_work_map(con)
    safe_limit = max(1, min(1000, int(limit)))
    safe_offset = max(0, int(offset))
    total_row = _exec_one(
        con,
        """
        SELECT count(*)::int AS c
        FROM ONLY sessions.links l
        JOIN ONLY sessions.sessions s ON s.id = l.from_id
        WHERE l.type = 'link'
          AND l.status = 'new'
          AND (coalesce(l.flags, 0) & %s) = 0
          AND (coalesce(s.flags, 0) & %s) = 0
        """,
        (INACTIVE_MASK, FLAG_DELETED),
    )
    total = int((total_row or {}).get("c") or 0)
    rows = _exec_rows(
        con,
        """
        SELECT l.id::text AS link_id,
               l.from_id::text AS session_id,
               l.to_id::text AS work_id,
               coalesce(l.status, '') AS status,
               l.meta AS link_meta,
               l.data AS link_data,
               coalesce(l.updated, l.created) AS updated,
               coalesce(NULLIF(trim(s.meta->>'harness'), ''), NULLIF(trim(s.kind), ''), 'unknown') AS harness,
               s.meta->>'uid' AS uid,
               coalesce(s.meta->>'display_name', s.data->>'title', s.data->>'topic', s.meta->>'uid') AS session_title,
               coalesce(s.data->>'host', s.meta->>'host', '') AS host,
               coalesce(s.data->>'cwd', '') AS cwd
        FROM ONLY sessions.links l
        JOIN ONLY sessions.sessions s ON s.id = l.from_id
        WHERE l.type = 'link'
          AND l.status = 'new'
          AND (coalesce(l.flags, 0) & %s) = 0
          AND (coalesce(s.flags, 0) & %s) = 0
        ORDER BY coalesce(l.updated, l.created) DESC NULLS LAST, l.id ASC
        LIMIT %s OFFSET %s
        """,
        (INACTIVE_MASK, FLAG_DELETED, safe_limit, safe_offset),
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        wid = str(r["work_id"])
        anc = work_ancestry(work_by_id, wid)
        wlabel = format_work_label(
            epic_name=anc["epic_name"],
            project_name=anc["project_name"],
            task_name=anc["task_name"],
        )
        meta = r.get("link_meta") if isinstance(r.get("link_meta"), Mapping) else {}
        gen = meta.get("generated") if isinstance(meta.get("generated"), Mapping) else {}
        data = r.get("link_data") if isinstance(r.get("link_data"), Mapping) else {}
        items.append({
            "link_id": str(r["link_id"]),
            "session_id": str(r["session_id"]),
            "uid": str(r.get("uid") or ""),
            "harness": normalize_harness(str(r.get("harness") or "")) or str(r.get("harness") or "unknown"),
            "session_title": str(r.get("session_title") or r.get("uid") or ""),
            "host": str(r.get("host") or ""),
            "cwd": str(r.get("cwd") or ""),
            "work_id": wid,
            "work_type": str((work_by_id.get(wid) or {}).get("type") or "work"),
            "work_chain": anc["work_chain"] or wid,
            "work_label": wlabel or anc["work_chain"] or wid,
            "status": str(r.get("status") or ""),
            "confidence": gen.get("confidence"),
            "method": str(gen.get("method") or gen.get("by") or ""),
            "evidence": str(meta.get("evidence") or data.get("conclusion") or ""),
            "updated": _iso_or_none(r.get("updated")),
        })
    return {"total": total, "limit": safe_limit, "offset": safe_offset, "items": items}


def rule_session_link(
    con: Any,
    link_id: str,
    *,
    decision: str,
    by: str = HUMAN_ACTOR,
    why: str = "",
) -> dict[str, Any]:
    """Verify (`approve`) or `reject` a `sessions.links` proposal."""
    lid = _validate_uuid(link_id, "link_id")
    norm = str(decision or "").strip().lower()
    if norm not in ("approve", "reject"):
        raise ValueError(f"invalid decision {decision!r}; expected 'approve' or 'reject'")
    state = "approved" if norm == "approve" else "rejected"
    new_status = str(Status.ACTIVE if norm == "approve" else Status.REJECTED)
    entry: dict[str, str] = {"by": by, "state": state, "at": _now_la_iso()}
    if why.strip():
        entry["why"] = why.strip()
    append_json = json.dumps([entry], ensure_ascii=False)
    verified_sql = _VERIFIED_APPEND_SQL.format(col="meta")

    if norm == "approve":
        flags_sql = "(coalesce(flags, 0)::int & %s)::smallint"
        flag_params: tuple[Any, ...] = (CLEAR_STATUS_MASK,)
    else:
        flags_sql = "((coalesce(flags, 0)::int & %s) | %s)::smallint"
        flag_params = (CLEAR_STATUS_MASK, FLAG_DELETED)

    row = _exec_one(
        con,
        f"""
        UPDATE ONLY sessions.links
        SET status = %s,
            flags = {flags_sql},
            meta = {verified_sql},
            updated = now()
        WHERE id = %s::uuid
        RETURNING id::text AS id, status, flags, from_id::text AS from_id, to_id::text AS to_id
        """,
        (new_status, *flag_params, append_json, append_json, append_json, lid),
    )
    if row is None:
        raise LookupError(f"session link {lid} not found")
    return dict(row)


def archive_session(
    con: Any,
    session_id: str,
    *,
    archived: bool = True,
    by: str = HUMAN_ACTOR,
    why: str = "",
) -> dict[str, Any]:
    """Archive or unarchive a session record in `sessions.sessions` with `meta.verified` audit trail."""
    sid = _validate_uuid(session_id, "session_id")
    cur_row = _exec_one(
        con,
        "SELECT id::text AS id, title, data->>'title' AS data_title, meta->>'display_name' AS meta_display_name, "
        "coalesce(status, '') AS status, meta->>'archived_prev_status' AS prev_status "
        "FROM ONLY sessions.sessions WHERE id = %s::uuid",
        (sid,),
    )
    if cur_row is None:
        raise LookupError(f"session {sid} not found")
    if not archived and is_retired_session_title(
        cur_row.get("title"),
        cur_row.get("data_title"),
        cur_row.get("meta_display_name"),
    ):
        raise ValueError(f"Cannot unarchive retired session {sid}")

    if archived:
        target_status = Status.ARCHIVED
        prev_status = str(cur_row.get("status") or "").strip()
        save_prev = str(Status.NEW) if prev_status == str(Status.NEW) else str(Status.ACTIVE)
    else:
        restored = str(cur_row.get("prev_status") or "").strip()
        target_status = Status.NEW if restored == str(Status.NEW) else Status.ACTIVE
        save_prev = None

    entry: dict[str, str] = {"by": by, "state": "archived" if archived else "unarchived", "at": _now_la_iso()}
    if why.strip():
        entry["why"] = why.strip()
    append_json = json.dumps([entry], ensure_ascii=False)
    verified_sql = _VERIFIED_APPEND_SQL.format(col="meta")
    flags_sql = "((coalesce(flags, 0)::int & %s) | %s)::smallint"
    flag_params = (CLEAR_STATUS_MASK, int(target_status.flag))

    if archived:
        meta_sql = f"jsonb_set({verified_sql}, '{{archived_prev_status}}', %s::jsonb, true)"
        meta_params: tuple[Any, ...] = (append_json, append_json, append_json, json.dumps(save_prev))
    else:
        meta_sql = f"({verified_sql}) - 'archived_prev_status'"
        meta_params = (append_json, append_json, append_json)

    row = _exec_one(
        con,
        f"""
        UPDATE ONLY sessions.sessions
        SET status = %s,
            flags = {flags_sql},
            meta = {meta_sql},
            updated = now()
        WHERE id = %s::uuid
        RETURNING id::text AS id, status, flags
        """,
        (str(target_status), *flag_params, *meta_params, sid),
    )
    if row is None:
        raise LookupError(f"session {sid} not found")
    return dict(row)


# region - quotas and usage
# .. Quota snapshots pushed by `statusline` (Claude Code, Codex, Antigravity) land in `sessions.quotas`, one quota per
# .. `(provider, bucket, window_label, account)`; token usage the hook sends with live-ingest is each session's total so
# .. far in `sessions.sessions.data->'usage'`, with 15-minute UTC `buckets` of the same counts. Rates live in the
# .. caller's pricing YAML (`models: {name: {input, output, cache_read, cache_write}}` in USD per 1M tokens, `aliases`).
# endregion
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
_RATE_OF = (("input_tokens", "input"), ("output_tokens", "output"), ("cache_read_tokens", "cache_read"),
            ("cache_write_tokens", "cache_write"))
QUOTA_DEDUPE_SECONDS = 30
QUOTA_RETENTION_DAYS = 30
QUOTA_PRUNE_EVERY_SECONDS = 3600
SHARD_SESSIONS_QUOTAS = 0x2004
QUOTAS_DDL_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS sessions.quotas () INHERITS (sessions.records);",
    f"""
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_attribute WHERE attrelid = 'sessions.quotas'::regclass AND attname = 'id' AND atthasdef
        ) THEN
            ALTER TABLE ONLY sessions.quotas ALTER COLUMN id SET DEFAULT shard_uuidv8({SHARD_SESSIONS_QUOTAS});
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint WHERE conrelid = 'sessions.quotas'::regclass AND contype = 'p'
        ) THEN
            ALTER TABLE ONLY sessions.quotas ADD PRIMARY KEY (id);
        END IF;
    END $$;
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sessions_quotas_latest
        ON sessions.quotas ((data->>'provider'), (data->>'bucket'), (data->>'window_label'), ts DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sessions_quotas_harness
        ON sessions.quotas ((data->>'provider'), (data->>'harness'), ts DESC);
    """,
)
BURN_MIN_MINUTES = 15
BURN_MAX_MINUTES = 60
QUOTA_FRESH_SECONDS = 1800  # .. a snapshot older than this never stands for its provider or account while a fresher one exists
FLOOR_PCT = 5.0  # .. remaining percentage whose crossing `quota_burn` projects besides exhaustion
SAME_RESET_SECONDS = 300  # .. Codex derives resets_at from a countdown, so one window's snapshots differ by seconds
USAGE_WINDOWS = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1), "6h": timedelta(hours=6),
                 "24h": timedelta(hours=24), "7d": timedelta(days=7)}
USAGE_GROUPS = ("host", "agent", "session", "model", "harness")
TOP_SESSIONS = 15


def load_pricing_table(pricing_path: str | None = None) -> dict[str, Any]:
    """The pricing YAML at `pricing_path` or `LLM_PRICING_PATH`, with `pricing_error` None; without a path or with an
    unreadable file, no models and the reason in `pricing_error`."""
    path = pricing_path or os.environ.get("LLM_PRICING_PATH")
    if not path:
        return {"models": {}, "aliases": {}, "pricing_error": "no pricing table: pass pricing_path or set LLM_PRICING_PATH"}
    import yaml
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            table = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        return {"models": {}, "aliases": {}, "pricing_error": f"{path}: {exc}"}
    if not isinstance(table, dict) or not isinstance(table.get("models"), dict):
        return {"models": {}, "aliases": {}, "pricing_error": f"{path}: no `models` mapping"}
    return {**table, "models": {str(k).lower(): v for k, v in table["models"].items()},
            "aliases": {str(k).lower(): str(v).lower() for k, v in (table.get("aliases") or {}).items()},
            "pricing_error": None}


def model_rates(model: str, pricing: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Rates of `model`: its alias's or its own name exactly, else the longest model name it starts with."""
    models = pricing.get("models") or {}
    name = str(model or "").strip().lower()
    name = (pricing.get("aliases") or {}).get(name, name)
    if name in models:
        return models[name]
    best = max((k for k in models if name.startswith(k)), key=len, default=None)
    return models[best] if best else None


def estimate_cost_usd(by_model: Mapping[str, Mapping[str, Any]], pricing: Mapping[str, Any]) -> dict[str, Any]:
    """List-price cost of `{model: {input_tokens, output_tokens, cache_read_tokens, cache_write_tokens}}`."""
    model_costs: dict[str, float] = {}
    unpriced: list[str] = []
    for model, row in (by_model or {}).items():
        rates = model_rates(model, pricing)
        if rates is None:
            unpriced.append(model)
            continue
        model_costs[model] = round(sum(int(row.get(k) or 0) * float(rates.get(r) or 0) for k, r in _RATE_OF) / 1_000_000, 6)
    return {"estimated_cost_usd": round(sum(model_costs.values()), 6), "model_costs": model_costs,
            "unpriced_models": sorted(unpriced)}


def ensure_quotas_schema(con: Any) -> None:
    with con.cursor() as cur:
        for statement in QUOTAS_DDL_STATEMENTS:
            cur.execute(statement)


def _ts_or_none(val: Any, label: str) -> datetime | None:
    if val in (None, ""):
        return None
    if isinstance(val, (int, float)):
        return datetime.fromtimestamp(float(val), UTC)
    try:
        ts = datetime.fromisoformat(str(val).strip())
    except ValueError as exc:
        raise ValueError(f"invalid {label}: {val!r}") from exc
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def normalize_quota_snapshot(raw: Any) -> dict[str, Any]:
    """A pushed snapshot checked: provider, bucket and window_label named, a used or remaining percentage given (the
    other derived), timestamps as ISO text or epoch seconds."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"snapshot is not an object: {raw!r}")
    snap: dict[str, Any] = {}
    for key in ("provider", "bucket", "window_label"):
        snap[key] = str(raw.get(key) or "").strip()
        if not snap[key]:
            raise ValueError(f"snapshot has no {key}: {dict(raw)!r}")
    for key in ("harness", "host", "account"):
        snap[key] = str(raw.get(key) or "").strip() or None
    pct = {}
    for key in ("used_pct", "remaining_pct"):
        val = raw.get(key)
        try:
            pct[key] = None if val is None else float(val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"snapshot {key} is not a number: {val!r}") from exc
    if pct["used_pct"] is None and pct["remaining_pct"] is None:
        raise ValueError(f"snapshot has neither used_pct nor remaining_pct: {dict(raw)!r}")
    snap["used_pct"] = pct["used_pct"] if pct["used_pct"] is not None else 100.0 - pct["remaining_pct"]
    snap["remaining_pct"] = pct["remaining_pct"] if pct["remaining_pct"] is not None else 100.0 - pct["used_pct"]
    snap["resets_at"] = _ts_or_none(raw.get("resets_at"), "resets_at")
    snap["captured_at"] = _ts_or_none(raw.get("captured_at"), "captured_at")
    raw_json = raw.get("raw_json")
    if raw_json is not None and not isinstance(raw_json, (Mapping, list)):
        raise ValueError(f"snapshot raw_json is not an object: {raw_json!r}")
    snap["raw_json"] = raw_json
    return snap


def insert_quota_snapshots(con: Any, snapshots: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Normalized snapshots stored, except one equal to a row of the last QUOTA_DEDUPE_SECONDS (same provider, bucket,
    window, account, host, used_pct to 0.01 and reset): several hosts push one account's quota."""
    inserted = 0
    with con.cursor() as cur:
        for s in snapshots:
            title = "/".join(p for p in (s["provider"], s["harness"], s["account"], s["window_label"]) if p)
            data = {key: s[key] for key in ("provider", "harness", "account", "host", "bucket", "window_label",
                                           "used_pct", "remaining_pct", "raw_json")}
            data["resets_at"] = _iso_or_none(s["resets_at"])
            # .. The parent generates title from meta and ts from the lower bound of span.
            cur.execute(
                """
                INSERT INTO sessions.quotas (id, type, kind, status, flags, meta, span, data)
                SELECT s.id, 'quota', s.kind, 'active', 0, jsonb_build_object('display_name', s.title),
                       tstzrange(s.captured_at, s.captured_at + interval '1 second', '[)'), s.data
                FROM (VALUES (%s::uuid, %s::text, %s::text, coalesce(%s::timestamptz, now()), %s::jsonb))
                     AS s(id, kind, title, captured_at, data)
                WHERE NOT EXISTS (
                    SELECT 1 FROM ONLY sessions.quotas q
                    WHERE q.data->>'provider' = s.data->>'provider' AND q.data->>'bucket' = s.data->>'bucket'
                      AND q.data->>'window_label' = s.data->>'window_label'
                      AND coalesce(q.data->>'account', '') = coalesce(s.data->>'account', '')
                      AND q.data->>'host' IS NOT DISTINCT FROM s.data->>'host'
                      AND round((q.data->>'used_pct')::numeric, 2) = round((s.data->>'used_pct')::numeric, 2)
                      AND (q.data->>'resets_at')::timestamptz IS NOT DISTINCT FROM (s.data->>'resets_at')::timestamptz
                      AND q.ts > now() - make_interval(secs => %s)
                )
                """,
                (str(ShardUUID.create(SHARD_SESSIONS_QUOTAS)), s["harness"] or s["provider"], title,
                 s["captured_at"], json.dumps(data), QUOTA_DEDUPE_SECONDS),
            )
            inserted += max(0, cur.rowcount or 0)
    return {"inserted": inserted, "deduped": len(snapshots) - inserted}


def prune_quotas(con: Any) -> int:
    with con.cursor() as cur:
        cur.execute("DELETE FROM ONLY sessions.quotas WHERE ts < now() - make_interval(days => %s)",
                    (QUOTA_RETENTION_DAYS,))
        return max(0, cur.rowcount or 0)


def _epoch(val: Any) -> float | None:
    ts = val if isinstance(val, datetime) else _ts_or_none(val, "timestamp")
    return ts.timestamp() if ts else None


def quota_burn(history: Sequence[Sequence[Any]], *, used_pct: float | None, resets_at: Any, captured_at: Any,
               now: datetime, floor_pct: float = FLOOR_PCT, host: str | None = None) -> dict[str, Any]:
    """Burn rate of one quota from its snapshots `[(captured_at, used_pct, resets_at[, host]), ...]`: the monotonic slope
    from the earliest snapshot of the same window within BURN_MAX_MINUTES before the latest, once they span
    BURN_MIN_MINUTES (filtered to `host` when history rows carry one, and deduplicated via a non-decreasing running max
    so polling jitter or stale cached reads never invert or skew the slope); the exhaustion that slope projects, and
    when `floor_pct` remains (already reached: the latest snapshot, 0 minutes); seconds since the latest snapshot."""
    latest_t = _epoch(captured_at)
    reset_t = _epoch(resets_at)
    out: dict[str, Any] = {"burn_rate_pct_per_hr": None, "projected_exhaustion_at": None, "exhausts_before_reset": None,
                           "projected_floor_pct": floor_pct, "projected_floor_at": None, "eta_floor_minutes": None,
                           "floor_before_reset": None,
                           "stale_seconds": round(now.timestamp() - latest_t, 1) if latest_t else None}
    if used_pct is not None and 100.0 - float(used_pct) <= floor_pct:
        out["projected_floor_at"] = datetime.fromtimestamp(latest_t, UTC).isoformat() if latest_t else None
        out["eta_floor_minutes"], out["floor_before_reset"] = 0.0, True
    same: list[tuple[float, float]] = []
    for row in history:
        if host is not None and len(row) >= 4 and row[3] != host:
            continue
        t_raw, used, r_raw = row[0], row[1], row[2]
        t, r = _epoch(t_raw), _epoch(r_raw)
        if t is None or used is None or latest_t is None or not 0 <= latest_t - t <= BURN_MAX_MINUTES * 60:
            continue
        if (r is None) != (reset_t is None) or (r is not None and abs(r - reset_t) > SAME_RESET_SECONDS):
            continue
        same.append((t, float(used)))
    if used_pct is None or not same:
        return out
    same.sort(key=lambda p: p[0])
    # .. within a fixed window, true quota usage is non-decreasing; collapse backwards cache dips monotonically
    mono: list[tuple[float, float]] = []
    peak = -1.0
    for t, u in same:
        if u > peak:
            peak = u
        if mono and mono[-1][0] == t:
            mono[-1] = (t, peak)
        else:
            mono.append((t, peak))
    t0, used0 = mono[0]
    used_now = max(float(used_pct), peak)
    hours = (latest_t - t0) / 3600
    if hours * 60 < BURN_MIN_MINUTES:
        return out
    rate = (used_now - used0) / hours
    out["burn_rate_pct_per_hr"] = round(rate, 3)
    if rate > 0:
        exhaust = latest_t + max(0.0, 100.0 - used_now) / rate * 3600
        out["projected_exhaustion_at"] = datetime.fromtimestamp(exhaust, UTC).isoformat()
        out["exhausts_before_reset"] = exhaust < reset_t if reset_t else True
        if out["eta_floor_minutes"] is None:
            floor = latest_t + (100.0 - floor_pct - used_now) / rate * 3600
            out["projected_floor_at"] = datetime.fromtimestamp(floor, UTC).isoformat()
            out["eta_floor_minutes"] = round((floor - latest_t) / 60, 1)
            out["floor_before_reset"] = floor < reset_t if reset_t else True
    return out


def current_quotas(rows: Sequence[Mapping[str, Any]], now: datetime) -> tuple[list[Mapping[str, Any]], dict[str, int]]:
    """Of the latest snapshots per `(host, provider, bucket, window_label, account)`, the latest per quota over all hosts
    that still stands, and how many were left out for each reason. A left-out snapshot still testifies to which account
    its host uses. Among fresh hosts reporting the same reset window, higher `used_pct` wins so a host with an older
    local cache never rolls the quota backwards."""
    def fresh(row: Mapping[str, Any]) -> bool:
        return (now - row["captured_at"]).total_seconds() <= QUOTA_FRESH_SECONDS

    def reason(r: Mapping[str, Any]) -> str | None:
        at, provider, account = r["captured_at"], r["provider"], r.get("account")
        if r.get("resets_at") and r["resets_at"] <= now:
            return "expired_window"
        for o in rows:
            newer = o["captured_at"] > at
            same_host = r.get("host") is not None and o.get("host") == r["host"]
            if provider == "antigravity" and account is None and o["provider"] == "google" and newer \
                    and (same_host or (fresh(o) and not fresh(r))):
                return "legacy_provider"
            if o["provider"] != provider or o.get("account") == account or not newer:
                continue
            if same_host:
                return "superseded_on_host"
            if o["bucket"] == r["bucket"] and fresh(o) and not fresh(r):
                return "retired_account"
        return None

    current: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    excluded: dict[str, int] = {}
    for r in rows:
        if why := reason(r):
            excluded[why] = excluded.get(why, 0) + 1
            continue
        key = (r["provider"], r["bucket"], r["window_label"], r.get("account"))
        prev = current.get(key)
        if prev is None:
            current[key] = r
            continue
        r_reset, p_reset = _epoch(r.get("resets_at")), _epoch(prev.get("resets_at"))
        same_window = r_reset is not None and p_reset is not None and abs(r_reset - p_reset) <= SAME_RESET_SECONDS
        if same_window:
            r_rank = (fresh(r), round(float(r.get("used_pct") or 0.0), 2), r["captured_at"])
            p_rank = (fresh(prev), round(float(prev.get("used_pct") or 0.0), 2), prev["captured_at"])
            if r_rank > p_rank:
                current[key] = r
        elif r["captured_at"] > prev["captured_at"]:
            current[key] = r
    return list(current.values()), excluded


def list_quotas(con: Any, *, now: datetime | None = None, floor_pct: float = FLOOR_PCT) -> dict[str, Any]:
    """The latest standing snapshot (`current_quotas`) of each `(provider, bucket, window_label, account)` with its burn rate and its ETA to
    `floor_pct` remaining, and the quota with the least headroom per provider (`providers`) and per
    `provider:account` (`accounts`), a stale one (QUOTA_FRESH_SECONDS) only where all are. `excluded` counts the
    superseded and expired host snapshots left out, by reason; `sessions.quotas` keeps them."""
    if not 0.0 <= floor_pct < 100.0:
        raise ValueError(f"floor_pct must be at least 0 and below 100: {floor_pct!r}")
    now = now or datetime.now(UTC)
    # ponytail: DISTINCT ON walks the whole index; a table of latest rows per key if 30 days of snapshots get slow
    rows = _exec_rows(
        con,
        """
        WITH latest AS (
            SELECT DISTINCT ON (data->>'provider', data->>'bucket', data->>'window_label', coalesce(data->>'account', ''),
                                data->>'host')
                   data, ts
            FROM ONLY sessions.quotas
            ORDER BY data->>'provider', data->>'bucket', data->>'window_label', coalesce(data->>'account', ''),
                     data->>'host', ts DESC
        )
        SELECT l.data->>'provider' AS provider, l.data->>'harness' AS harness, l.data->>'bucket' AS bucket,
               l.data->>'window_label' AS window_label, (l.data->>'used_pct')::double precision AS used_pct,
               (l.data->>'remaining_pct')::double precision AS remaining_pct, (l.data->>'resets_at')::timestamptz AS resets_at,
               l.data->>'host' AS host, l.data->>'account' AS account, l.ts AS captured_at, l.data->'raw_json' AS raw_json,
               coalesce(h.history, '[]'::json) AS history
        FROM latest l
        LEFT JOIN LATERAL (
            SELECT json_agg(json_build_array(q.ts, (q.data->>'used_pct')::double precision, q.data->>'resets_at', q.data->>'host')
                            ORDER BY q.ts) AS history
            FROM ONLY sessions.quotas q
            WHERE q.data->>'provider' = l.data->>'provider' AND q.data->>'bucket' = l.data->>'bucket'
              AND q.data->>'window_label' = l.data->>'window_label'
              AND coalesce(q.data->>'account', '') = coalesce(l.data->>'account', '')
              AND q.data->>'host' IS NOT DISTINCT FROM l.data->>'host'
              AND q.ts >= l.ts - make_interval(mins => %s)
        ) h ON true
        ORDER BY l.data->>'provider', l.data->>'bucket', l.data->>'window_label', coalesce(l.data->>'account', '')
        """,
        (BURN_MAX_MINUTES,),
    )
    items: list[dict[str, Any]] = []
    providers: dict[str, dict[str, Any]] = {}
    accounts: dict[str, dict[str, Any]] = {}
    rows, excluded = current_quotas(rows, now)
    for r in rows:
        history = r.get("history")
        history = json.loads(history) if isinstance(history, str) else history or []
        item = {k: r.get(k) for k in ("provider", "harness", "bucket", "window_label", "used_pct", "remaining_pct",
                                      "host", "account", "raw_json")}
        item["resets_at"] = _iso_or_none(r.get("resets_at"))
        item["captured_at"] = _iso_or_none(r.get("captured_at"))
        item.update(quota_burn(history, used_pct=r.get("used_pct"), resets_at=r.get("resets_at"),
                               captured_at=r.get("captured_at"), now=now, floor_pct=floor_pct, host=r.get("host")))
        items.append(item)
        if item["remaining_pct"] is None:
            continue
        for tightest, key in ((providers, item["provider"]), (accounts, f"{item['provider']}:{item['account'] or ''}")):
            head = tightest.get(key)
            if head is None or ((item["stale_seconds"] > QUOTA_FRESH_SECONDS, item["remaining_pct"])
                                < (head["stale_seconds"] > QUOTA_FRESH_SECONDS, head["min_remaining_pct"])):
                tightest[key] = {
                    "min_remaining_pct": item["remaining_pct"], "account": item["account"], "bucket": item["bucket"],
                    "window_label": item["window_label"], "resets_at": item["resets_at"],
                    "burn_rate_pct_per_hr": item["burn_rate_pct_per_hr"],
                    "projected_exhaustion_at": item["projected_exhaustion_at"],
                    "projected_floor_at": item["projected_floor_at"], "eta_floor_minutes": item["eta_floor_minutes"],
                    "floor_before_reset": item["floor_before_reset"], "stale_seconds": item["stale_seconds"],
                }
    return {"generated_at": now.isoformat(), "floor_pct": floor_pct, "items": items, "providers": providers,
            "accounts": accounts, "excluded": excluded}


def _tokens(row: Mapping[str, Any]) -> int:
    return sum(int(row.get(k) or 0) for k in USAGE_KEYS)


def window_usage(buckets: Mapping[str, Any], since: datetime) -> dict[str, Any]:
    """Totals and `by_model` of the 15-minute usage buckets (`YYYY-MM-DDTHH:MMZ`) starting at or after `since`; `{}`
    when none does."""
    out: dict[str, Any] = {"by_model": {}}
    for key, bucket in buckets.items():
        if _ts_or_none(key, "usage bucket") < since:
            continue
        for model, row in (bucket.get("by_model") or {}).items():
            acc = out["by_model"].setdefault(model, dict.fromkeys(USAGE_KEYS, 0))
            for k in USAGE_KEYS:
                n = int(row.get(k) or 0)
                acc[k] += n
                out[k] = out.get(k, 0) + n
    return out if out["by_model"] else {}


def usage_report(con: Any, *, window: str = "24h", group_by: str = "host", pricing: Mapping[str, Any] | None = None,
                 litellm_spend_fn: Callable[..., Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Token usage and its list-price cost in `window`, grouped by `group_by`: fleet totals, each group's share, the top
    sessions; `litellm_spend` from `litellm_spend_fn(window=, since=)` when given. A session with usage `buckets` counts
    only the buckets inside `window` and is left out without any; a session without them counts its whole total
    (`legacy_sessions`)."""
    if window not in USAGE_WINDOWS:
        raise ValueError(f"window must be one of {', '.join(USAGE_WINDOWS)}: {window!r}")
    if group_by not in USAGE_GROUPS:
        raise ValueError(f"group_by must be one of {', '.join(USAGE_GROUPS)}: {group_by!r}")
    pricing = pricing if pricing is not None else load_pricing_table()
    now = now or datetime.now(UTC)
    since = now - USAGE_WINDOWS[window]
    rows = _exec_rows(
        con,
        """
        SELECT s.id::text AS id,
               s.meta->>'uid' AS uid,
               lower(coalesce(NULLIF(trim(s.data->>'host'), ''), NULLIF(trim(s.meta->>'host'), ''), '')) AS host,
               coalesce(NULLIF(trim(s.meta->>'harness'), ''), NULLIF(trim(s.kind), ''), 'unknown') AS harness,
               coalesce(s.meta->>'display_name', s.data->>'title', s.data->>'topic', s.meta->>'uid') AS title,
               s.parent_id::text AS parent_id,
               (s.parent_id IS NOT NULL OR s.data->>'subagent' = 'true') AS subagent,
               s.data->'models' AS models,
               s.data->'usage' AS usage,
               ag.agent
        FROM ONLY sessions.sessions s
        LEFT JOIN LATERAL (
            SELECT coalesce(e.meta->>'slug', e.data->>'slug', e.title) AS agent
            FROM ONLY ld.links l
            JOIN ONLY ld.entities e ON e.id = l.from_id
            WHERE l.to_id IN (s.id, s.parent_id) AND e.type = 'agent'
              AND l.type IN ('canonical_session', 'active_session', 'agent_session')
              AND (coalesce(l.flags, 0) & %s) = 0 AND (coalesce(e.flags, 0) & %s) = 0
            ORDER BY (l.to_id = s.id) DESC
            LIMIT 1
        ) ag ON true
        WHERE jsonb_typeof(s.data->'usage') = 'object'
          AND (coalesce(s.flags, 0) & %s) = 0
          AND greatest(upper(s.span), s.updated) >= %s
        """,
        (INACTIVE_MASK, INACTIVE_MASK, FLAG_DELETED, since),
    )
    totals: dict[str, Any] = {"sessions": 0, **dict.fromkeys(USAGE_KEYS, 0), "estimated_cost_usd": 0.0}
    groups: dict[str, dict[str, Any]] = {}
    sessions: list[dict[str, Any]] = []
    unpriced: set[str] = set()
    bucketed = legacy = 0
    for r in rows:
        usage = r.get("usage")
        usage = json.loads(usage) if isinstance(usage, str) else usage or {}
        if isinstance(usage.get("buckets"), Mapping) and usage["buckets"]:
            usage = window_usage(usage["buckets"], since)
            if not usage:
                continue
            bucketed += 1
        else:
            legacy += 1
        by_model = usage.get("by_model") if isinstance(usage.get("by_model"), Mapping) else {}
        cost = estimate_cost_usd(by_model, pricing)
        unpriced.update(cost["unpriced_models"])
        harness = normalize_harness(str(r.get("harness") or "")) or str(r.get("harness") or "unknown")
        session = {
            "id": r["id"], "uid": r.get("uid"), "host": r.get("host") or "", "harness": harness,
            "agent": r.get("agent"), "title": r.get("title"), "subagent": bool(r.get("subagent")),
            "parent_id": r.get("parent_id"), "models": sorted(by_model) or list(r.get("models") or []),
            **{k: int(usage.get(k) or 0) for k in USAGE_KEYS}, "estimated_cost_usd": cost["estimated_cost_usd"],
        }
        sessions.append(session)
        totals["sessions"] += 1
        totals["estimated_cost_usd"] += session["estimated_cost_usd"]
        for k in USAGE_KEYS:
            totals[k] += session[k]
        if group_by == "model":
            parts = [(m, row, cost["model_costs"].get(m, 0.0)) for m, row in by_model.items()]
        else:
            key = session["id"] if group_by == "session" else session[group_by] or "(none)"
            parts = [(key, session, session["estimated_cost_usd"])]
        for key, row, part_cost in parts:
            g = groups.setdefault(str(key), {"key": str(key), "sessions": 0, **dict.fromkeys(USAGE_KEYS, 0),
                                             "estimated_cost_usd": 0.0})
            g["sessions"] += 1
            g["estimated_cost_usd"] += part_cost
            for k in USAGE_KEYS:
                g[k] += int(row.get(k) or 0)
    total_cost, total_tokens = totals["estimated_cost_usd"], _tokens(totals)
    for g in groups.values():
        g["estimated_cost_usd"] = round(g["estimated_cost_usd"], 6)
        g["cost_share_pct"] = round(100 * g["estimated_cost_usd"] / total_cost, 2) if total_cost else None
        g["token_share_pct"] = round(100 * _tokens(g) / total_tokens, 2) if total_tokens else None
    totals["estimated_cost_usd"] = round(total_cost, 6)
    report: dict[str, Any] = {
        "window": window, "group_by": group_by, "since": since.isoformat(), "generated_at": now.isoformat(),
        "totals": totals, "bucketed_sessions": bucketed, "legacy_sessions": legacy,
        "groups": sorted(groups.values(), key=lambda g: (-g["estimated_cost_usd"], -_tokens(g), g["key"])),
        "top_sessions": sorted(sessions, key=lambda s: (-s["estimated_cost_usd"], -_tokens(s)))[:TOP_SESSIONS],
        "unpriced_models": sorted(unpriced), "pricing_error": pricing.get("pricing_error"),
    }
    if litellm_spend_fn is not None:
        try:
            report["litellm_spend"], report["litellm_error"] = litellm_spend_fn(window=window, since=since), None
        except Exception as exc:  # .. declared recovery: the token report stands; the spend source's failure is shown
            report["litellm_spend"], report["litellm_error"] = None, f"{type(exc).__name__}: {exc}"
    return report
# endregion


def register_session_manager_routes(
    app: Any,
    connect: Callable[[], AbstractContextManager[Any]],
    *,
    prefix: str = DEFAULT_ROUTE_PREFIX,
    pricing_path: str | None = None,
    litellm_spend_fn: Callable[..., Any] | None = None,
) -> None:
    """Mount the shared SessionManager API routes onto any FastAPI app over Postgres `d26`.

    `pricing_path` (else `LLM_PRICING_PATH`) prices `GET {prefix}/usage`, read on each request; `litellm_spend_fn(window=,
    since=)` adds the billed spend LiteLLM recorded."""
    from fastapi import Body, HTTPException, Query

    base = "/" + prefix.strip("/")
    quota_state: dict[str, Any] = {"schema": False, "pruned_at": None}

    def quotas_ready(con: Any) -> None:
        if not quota_state["schema"]:
            ensure_quotas_schema(con)
            con.commit()
            quota_state["schema"] = True

    @app.post(f"{base}/quotas")
    def sm_push_quotas(body: Any = Body(...)) -> dict[str, Any]:
        raw = body.get("snapshots") if isinstance(body, Mapping) and "snapshots" in body else body
        raw = [raw] if isinstance(raw, Mapping) else raw
        if not isinstance(raw, list) or not raw:
            raise HTTPException(422, "body must be {\"snapshots\": [...]} or one snapshot object")
        try:
            snaps = [normalize_quota_snapshot(s) for s in raw]
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        with connect() as con:
            quotas_ready(con)
            res: dict[str, Any] = insert_quota_snapshots(con, snaps)
            if quota_state["pruned_at"] is None or time.monotonic() - quota_state["pruned_at"] > QUOTA_PRUNE_EVERY_SECONDS:
                res["pruned"] = prune_quotas(con)
                quota_state["pruned_at"] = time.monotonic()
            con.commit()
            return res

    @app.get(f"{base}/quotas")
    def sm_list_quotas(floor_pct: float = Query(FLOOR_PCT, ge=0.0, lt=100.0)) -> dict[str, Any]:
        with connect() as con:
            quotas_ready(con)
            return list_quotas(con, floor_pct=floor_pct)

    @app.get(f"{base}/usage")
    def sm_usage(window: str = "24h", group_by: str = "host") -> dict[str, Any]:
        if window not in USAGE_WINDOWS or group_by not in USAGE_GROUPS:
            raise HTTPException(422, f"window is one of {', '.join(USAGE_WINDOWS)}; group_by one of {', '.join(USAGE_GROUPS)}")
        with connect() as con:
            return usage_report(con, window=window, group_by=group_by, pricing=load_pricing_table(pricing_path),
                                litellm_spend_fn=litellm_spend_fn)

    @app.get(f"{base}/sessions")
    def sm_list_sessions(
        q: str | None = None,
        harness: str | None = None,
        host: str | None = None,
        status: str = "active",
        linked_only: bool = False,
        include_subagents: bool = False,
        limit: int = Query(1000, ge=0, le=50000),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        with connect() as con:
            return list_sessions_with_work(
                con,
                q=q,
                harness=harness,
                host=host,
                status=status,
                linked_only=linked_only,
                include_subagents=include_subagents,
                limit=limit,
                offset=offset,
            )

    @app.get(f"{base}/sessions/{{session_id}}/messages")
    def sm_session_messages(
        session_id: str,
        kind: str | None = None,
        q: str | None = None,
        limit: int = Query(200, ge=1, le=2000),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        try:
            with connect() as con:
                return list_session_messages(con, session_id, kind=kind, q=q, limit=limit, offset=offset)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(f"{base}/work-by-uid")
    def sm_work_by_uid() -> dict[str, Any]:
        with connect() as con:
            return {"items": load_work_by_uid(con)}

    @app.get(f"{base}/work-choices")
    def sm_work_choices(uid: str = Query("")) -> dict[str, Any]:
        with connect() as con:
            return list_work_choices_for_session(con, uid)

    @app.post(f"{base}/link")
    def sm_link_session(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        session_id = str(body.get("session_id") or "")
        work_id = str(body.get("work_id") or "")
        why = str(body.get("why") or "")
        by = str(body.get("by") or HUMAN_ACTOR)
        try:
            with connect() as con:
                res = link_session_to_work(con, session_id, work_id, by=by, why=why)
                con.commit()
                return res
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(f"{base}/proposals")
    def sm_list_proposals(
        limit: int = Query(200, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        with connect() as con:
            return list_pending_session_proposals(con, limit=limit, offset=offset)

    @app.post(f"{base}/proposals/{{link_id}}/rule")
    def sm_rule_proposal(link_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        decision = str(body.get("decision") or "")
        why = str(body.get("why") or "")
        by = str(body.get("by") or HUMAN_ACTOR)
        try:
            with connect() as con:
                res = rule_session_link(con, link_id, decision=decision, by=by, why=why)
                con.commit()
                return res
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post(f"{base}/sessions/{{session_id}}/archive")
    def sm_archive_session(session_id: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        archived = bool(body.get("archived", True))
        why = str(body.get("why") or "")
        by = str(body.get("by") or HUMAN_ACTOR)
        try:
            with connect() as con:
                res = archive_session(con, session_id, archived=archived, by=by, why=why)
                con.commit()
                return res
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc


def build_session_manager_app(dsn: str, *, prefix: str = DEFAULT_ROUTE_PREFIX) -> Any:
    """Create a standalone FastAPI application serving the shared SessionManager API over `dsn`."""
    import psycopg
    from fastapi import FastAPI
    from psycopg.rows import dict_row

    app = FastAPI(title="SessionManager API (d26)")

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(dsn, row_factory=dict_row)

    register_session_manager_routes(app, connect, prefix=prefix)
    return app


def _normalize_client_url(base_url: str, prefix: str) -> tuple[str, str]:
    """Split `base_url` into `(origin, full_prefix)` so `https://api.karel.in/ld/v1` routes to
    `/ld/v1/sessions/manager` and `https://d26.karel.in` routes to `/api/sessions/manager`."""
    raw = str(base_url).strip().rstrip("/")
    parsed = urlsplit(raw)
    base_path = parsed.path.rstrip("/")
    clean_prefix = "/" + prefix.strip("/")
    if base_path.casefold().endswith("/ld/v1"):
        if clean_prefix.casefold().startswith("/api/"):
            clean_prefix = clean_prefix[len("/api"):]
        full_prefix = f"{base_path}{clean_prefix}"
    elif not base_path and (parsed.hostname or "").casefold() == "api.karel.in":
        if clean_prefix.casefold().startswith("/api/"):
            clean_prefix = clean_prefix[len("/api"):]
        full_prefix = f"/ld/v1{clean_prefix}"
    elif base_path and (
        clean_prefix.casefold() == base_path.casefold()
        or clean_prefix.casefold().startswith(base_path.casefold() + "/")
    ):
        full_prefix = clean_prefix
    else:
        full_prefix = f"{base_path}{clean_prefix}"
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else raw
    return origin, full_prefix


class D26SessionManagerClient:
    """HTTP client for the shared `d26` SessionManager API (`/ld/v1/sessions/manager/*` or `/api/sessions/manager/*`)."""

    def __init__(
        self,
        base_url: str = DEFAULT_D26_API_URL,
        *,
        prefix: str = DEFAULT_ROUTE_PREFIX,
        timeout: float = 60.0,
        client: Any = None,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self._origin, self.prefix = _normalize_client_url(self.base_url, prefix)
        self._timeout = timeout
        self._injected = client

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        if self._injected is not None:
            resp = self._injected.request(method, path, params=clean_params, json=body)
        else:
            import httpx

            with httpx.Client(base_url=self._origin, timeout=self._timeout) as cli:
                resp = cli.request(method, path, params=clean_params, json=body)
        if resp.status_code >= 400:
            raise RuntimeError(f"{method} {self._origin}{path}: {resp.status_code} {resp.text[:500]}")
        return resp.json()

    def list_sessions_with_work(
        self,
        *,
        q: str | None = None,
        harness: str | None = None,
        host: str | None = None,
        status: str = "active",
        linked_only: bool = False,
        include_subagents: bool = False,
        limit: int = 1000,
        offset: int = 0,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"{self.prefix}/sessions",
            params={
                "q": q,
                "harness": harness,
                "host": host,
                "status": status,
                "linked_only": str(bool(linked_only)).lower(),
                "include_subagents": str(bool(include_subagents)).lower(),
                "limit": limit,
                "offset": offset,
            },
        )

    def session_messages(
        self,
        session_id: str,
        *,
        kind: str | None = None,
        q: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            f"{self.prefix}/sessions/{session_id}/messages",
            params={"kind": kind, "q": q, "limit": limit, "offset": offset},
        )

    def work_by_uid(self) -> dict[str, dict[str, Any]]:
        data = self._request("GET", f"{self.prefix}/work-by-uid")
        items = data.get("items")
        return dict(items) if isinstance(items, Mapping) else {}

    def work_choices(self, uid_or_id: str) -> dict[str, Any]:
        return self._request("GET", f"{self.prefix}/work-choices", params={"uid": uid_or_id})

    def link_session(self, session_id: str, work_id: str, *, why: str = "") -> dict[str, Any]:
        return self._request(
            "POST",
            f"{self.prefix}/link",
            body={"session_id": session_id, "work_id": work_id, "why": why},
        )

    def list_proposals(self, *, limit: int = 200, offset: int = 0) -> dict[str, Any]:
        return self._request("GET", f"{self.prefix}/proposals", params={"limit": limit, "offset": offset})

    def rule_proposal(self, link_id: str, decision: str, *, why: str = "") -> dict[str, Any]:
        return self._request(
            "POST",
            f"{self.prefix}/proposals/{link_id}/rule",
            body={"decision": decision, "why": why},
        )

    def archive_session(self, session_id: str, *, archived: bool = True, why: str = "") -> dict[str, Any]:
        return self._request(
            "POST",
            f"{self.prefix}/sessions/{session_id}/archive",
            body={"archived": bool(archived), "why": why},
        )
