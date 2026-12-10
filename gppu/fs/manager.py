"""Shared FileIndexer domain operations, FastAPI router, and HTTP API client (`gppu.fs.manager`).

Mirrors `gppu.sessions.manager` so FileIndexer uses the exact same shared TUI / service / web UI pattern:
- `d26` API mounts `register_fileindexer_routes(app, connect, prefix="/api/fs/indexer")` (or runs standalone
  via `build_fileindexer_app(dsn)`), serving locations, index statistics, hierarchy children, and details over
  Postgres `d26.fs.*` (`fs.locations`, `fs.files`, `fs.instances`, `fs.links`).
- FileIndexer TUI (`RAN/Systems/ld/fileindexer/tui.py`) reads the shared index through `D26FileIndexerClient`
  while local disk indexing stays local via `gppufs`.

All DB helpers accept any DB-API 2.0 connection (`psycopg` or `psycopg2`) and never commit internally.
"""

from __future__ import annotations

import socket
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, NamedTuple
from urllib.parse import unquote, urlsplit

from .. import Flags

DEFAULT_D26_API_URL = "https://api.karel.in/ld/v1"
DEFAULT_ROUTE_PREFIX = "/api/fs/indexer"

FLAG_DELETED = int(Flags.DELETED)
OUT_OF_SIGHT_MASK = int(Flags.SYSTEM | Flags.DELETED | Flags.HIDDEN | Flags.ARCHIVED)  # 30
FOLDER_TYPES: tuple[str, ...] = ("folder", "repo", "project_folder", "projects", "work", "sessionfolder")


class SpanRange(NamedTuple):
    """Hydrated `[lower, upper]` span compatible with `FileIndexerApp._span_label`."""

    lower: datetime | None
    upper: datetime | None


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


def _is_uuid(text: str) -> bool:
    try:
        uuid.UUID(str(text).strip())
        return True
    except (ValueError, AttributeError):
        return False


def _iso_or_none(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    s = str(val).strip()
    return s or None


def _parse_iso(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val
    s = str(val).strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _serialize_span(start: Any, end: Any) -> dict[str, str | None] | None:
    lo = _iso_or_none(start)
    hi = _iso_or_none(end)
    if lo is None and hi is None:
        return None
    return {"lower": lo, "upper": hi}


def hydrate_span(raw: Any) -> SpanRange | None:
    """Convert serialized `{lower, upper}` dict (or existing range) into a `SpanRange`."""
    if raw is None:
        return None
    if isinstance(raw, SpanRange):
        return raw
    if isinstance(raw, Mapping):
        lo = _parse_iso(raw.get("lower"))
        hi = _parse_iso(raw.get("upper"))
        if lo is None and hi is None:
            return None
        return SpanRange(lo, hi)
    return None


def _local_host(host: str | None) -> str:
    raw = str(host or "").strip() or socket.gethostname()
    return raw.split(".")[0].casefold()


def _load_locations_rows(con: Any) -> list[dict[str, Any]]:
    return _exec_rows(
        con,
        """
        SELECT id::text AS id,
               parent_id::text AS parent_id,
               type,
               kind,
               status,
               coalesce(flags, 0) AS flags,
               coalesce(NULLIF(title, ''), NULLIF(meta->>'display_name', ''), meta->>'uri', id::text) AS title,
               meta->>'uri' AS uri,
               data,
               meta,
               created,
               updated
        FROM ONLY fs.locations
        WHERE status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
        ORDER BY title ASC, id ASC
        """,
        (OUT_OF_SIGHT_MASK,),
    )


def list_fs_locations(con: Any) -> dict[str, Any]:
    """Return visible `fs.locations` records in LD 0.4.0 shape (`{items: [...]}`) for `gppu.fs.catalog.catalog()`."""
    rows = _load_locations_rows(con)
    items: list[dict[str, Any]] = []
    for r in rows:
        meta = dict(r.get("meta") or {})
        if r.get("uri") and not meta.get("uri"):
            meta["uri"] = r["uri"]
        if r.get("title") and not meta.get("display_name"):
            meta["display_name"] = r["title"]
        items.append({
            "id": str(r["id"]),
            "parent_id": str(r["parent_id"]) if r.get("parent_id") else None,
            "type": str(r.get("type") or "location"),
            "kind": r.get("kind"),
            "status": str(r.get("status") or "active"),
            "flags": int(r.get("flags") or 0),
            "title": str(r.get("title") or r["id"]),
            "data": dict(r.get("data") or {}),
            "meta": meta,
            "created": _iso_or_none(r.get("created")),
            "updated": _iso_or_none(r.get("updated")),
        })
    return {"total": len(items), "items": items}


def fileindexer_stats(con: Any) -> dict[str, Any]:
    """Aggregate FileIndexer statistics across `d26.fs.locations` and `d26.fs.files`."""
    loc_row = _exec_one(
        con,
        """
        SELECT count(*)::int AS locations
        FROM ONLY fs.locations
        WHERE status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
        """,
        (OUT_OF_SIGHT_MASK,),
    )
    file_row = _exec_one(
        con,
        """
        SELECT
            count(*) FILTER (
                WHERE type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false)
            )::int AS folders,
            count(*) FILTER (
                WHERE NOT (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))
            )::int AS files,
            coalesce(sum(
                CASE
                    WHEN NOT (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))
                     AND (data->>'size') ~ '^[0-9]+$'
                    THEN (data->>'size')::bigint
                    ELSE 0
                END
            ), 0)::bigint AS bytes,
            count(*) FILTER (WHERE type = 'markdown')::int AS notes,
            count(*) FILTER (WHERE type = 'session')::int AS sessions,
            min(lower(span)) AS first_modified,
            max(coalesce(upper(span), lower(span))) AS last_modified,
            max(updated) AS last_seen
        FROM ONLY fs.files
        WHERE status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
        """,
        (list(FOLDER_TYPES), list(FOLDER_TYPES), list(FOLDER_TYPES), OUT_OF_SIGHT_MASK),
    )
    fr = file_row or {}
    return {
        "locations": int((loc_row or {}).get("locations") or 0),
        "folders": int(fr.get("folders") or 0),
        "files": int(fr.get("files") or 0),
        "bytes": int(fr.get("bytes") or 0),
        "notes": int(fr.get("notes") or 0),
        "sessions": int(fr.get("sessions") or 0),
        "runs": "d26",
        "first_modified": _iso_or_none(fr.get("first_modified")),
        "last_modified": _iso_or_none(fr.get("last_modified")),
        "last_seen": _iso_or_none(fr.get("last_seen")),
    }


def _descendant_location_ids(loc_by_id: Mapping[str, Mapping[str, Any]], root_id: str) -> set[str]:
    children_map: dict[str | None, list[str]] = defaultdict(list)
    for lid, row in loc_by_id.items():
        children_map[row.get("parent_id")].append(lid)
    seen: set[str] = {root_id}
    stack = [root_id]
    while stack:
        cur = stack.pop()
        for child in children_map.get(cur, ()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def _resolve_location_id(loc_by_id: Mapping[str, Mapping[str, Any]], location_ref: str) -> str:
    needle = str(location_ref or "").strip()
    if not needle:
        raise ValueError("location_id must be non-empty")
    if needle in loc_by_id:
        return needle
    norm = needle.rstrip("/").casefold()
    for lid, row in loc_by_id.items():
        if str(row.get("uri") or "").rstrip("/").casefold() == norm:
            return lid
    raise LookupError(f"location {needle!r} not found in d26.fs.locations")


def _owner_location_id(
    con: Any,
    loc_by_id: Mapping[str, Mapping[str, Any]],
    parent_id: str | None,
) -> str:
    """Walk up `fs.files.parent_id` until hitting an owning `fs.locations.id`."""
    cur_pid = str(parent_id or "").strip()
    seen: set[str] = set()
    hops = 0
    while cur_pid and cur_pid not in seen and hops < 32:
        if cur_pid in loc_by_id:
            return cur_pid
        seen.add(cur_pid)
        prow = _exec_one(
            con,
            "SELECT parent_id::text AS parent_id FROM ONLY fs.files WHERE id = %s::uuid",
            (cur_pid,),
        )
        cur_pid = str(prow["parent_id"]) if prow and prow.get("parent_id") else ""
        hops += 1
    return ""


def _subtree_location_aggs(
    con: Any,
    loc_by_id: Mapping[str, Mapping[str, Any]],
    target_loc_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Aggregate folders, files, bytes, sessions, span, and direct-child presence across each location's full subtree."""
    if not target_loc_ids:
        return {}
    desc_by_target: dict[str, set[str]] = {
        tid: _descendant_location_ids(loc_by_id, tid)
        for tid in target_loc_ids
        if tid in loc_by_id
    }
    all_loc_ids = sorted({lid for dset in desc_by_target.values() for lid in dset})
    if not all_loc_ids:
        return {}

    rows = _exec_rows(
        con,
        """
        WITH RECURSIVE folder_map AS (
            SELECT id AS node_id, id AS loc_id, 0 AS depth
            FROM ONLY fs.locations
            WHERE id = ANY(%s::uuid[])
              AND status IS DISTINCT FROM 'rejected'
              AND (coalesce(flags, 0) & %s) = 0
            UNION ALL
            SELECT f.id AS node_id, fm.loc_id, fm.depth + 1
            FROM ONLY fs.files f
            JOIN folder_map fm ON f.parent_id = fm.node_id
            WHERE fm.depth < 32
              AND (f.type = ANY(%s::text[]) OR coalesce((f.data->>'is_folder')::boolean, false))
              AND f.status IS DISTINCT FROM 'rejected'
              AND (coalesce(f.flags, 0) & %s) = 0
        )
        SELECT fm.loc_id::text AS loc_id,
               count(*) FILTER (WHERE f.parent_id = fm.loc_id)::int AS direct_count,
               count(*) FILTER (
                   WHERE f.type = ANY(%s::text[]) OR coalesce((f.data->>'is_folder')::boolean, false)
               )::int AS folders,
               count(*) FILTER (
                   WHERE NOT (f.type = ANY(%s::text[]) OR coalesce((f.data->>'is_folder')::boolean, false))
               )::int AS files,
               coalesce(sum(
                   CASE
                       WHEN NOT (f.type = ANY(%s::text[]) OR coalesce((f.data->>'is_folder')::boolean, false))
                        AND (f.data->>'size') ~ '^[0-9]+$'
                       THEN (f.data->>'size')::bigint
                       ELSE 0
                   END
               ), 0)::bigint AS bytes,
               count(*) FILTER (WHERE f.type = 'session')::int AS sessions,
               min(lower(f.span)) AS span_start,
               max(coalesce(upper(f.span), lower(f.span))) AS span_end
        FROM folder_map fm
        JOIN ONLY fs.files f ON f.parent_id = fm.node_id
        WHERE f.status IS DISTINCT FROM 'rejected'
          AND (coalesce(f.flags, 0) & %s) = 0
        GROUP BY fm.loc_id
        """,
        (
            all_loc_ids,
            OUT_OF_SIGHT_MASK,
            list(FOLDER_TYPES),
            OUT_OF_SIGHT_MASK,
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
            OUT_OF_SIGHT_MASK,
        ),
    )
    per_loc: dict[str, dict[str, Any]] = {
        str(r["loc_id"]): {
            "direct_count": int(r.get("direct_count") or 0),
            "folders": int(r.get("folders") or 0),
            "files": int(r.get("files") or 0),
            "bytes": int(r.get("bytes") or 0),
            "sessions": int(r.get("sessions") or 0),
            "span_start": r.get("span_start"),
            "span_end": r.get("span_end"),
        }
        for r in rows
    }

    rolled: dict[str, dict[str, Any]] = {}
    for tid, dset in desc_by_target.items():
        parts = [per_loc[lid] for lid in dset if lid in per_loc]
        own = per_loc.get(tid)
        starts = [p["span_start"] for p in parts if p.get("span_start") is not None]
        ends = [p["span_end"] for p in parts if p.get("span_end") is not None]
        rolled[tid] = {
            "has_direct_children": bool(own and own["direct_count"] > 0),
            "folders": sum(p["folders"] for p in parts),
            "files": sum(p["files"] for p in parts),
            "bytes": sum(p["bytes"] for p in parts),
            "sessions": sum(p["sessions"] for p in parts),
            "span_start": min(starts) if starts else None,
            "span_end": max(ends) if ends else None,
        }
    return rolled


def _direct_children_agg(con: Any, parent_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    if not parent_ids:
        return {}
    rows = _exec_rows(
        con,
        """
        SELECT parent_id::text AS parent_id,
               count(*) FILTER (
                   WHERE type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false)
               )::int AS folders,
               count(*) FILTER (
                   WHERE NOT (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))
               )::int AS files,
               coalesce(sum(
                   CASE
                       WHEN NOT (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))
                        AND (data->>'size') ~ '^[0-9]+$'
                       THEN (data->>'size')::bigint
                       ELSE 0
                   END
               ), 0)::bigint AS bytes,
               count(*) FILTER (WHERE type = 'session')::int AS sessions,
               min(lower(span)) AS span_start,
               max(coalesce(upper(span), lower(span))) AS span_end
        FROM ONLY fs.files
        WHERE parent_id = ANY(%s::uuid[])
          AND status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
        GROUP BY parent_id
        """,
        (list(FOLDER_TYPES), list(FOLDER_TYPES), list(FOLDER_TYPES), list(parent_ids), OUT_OF_SIGHT_MASK),
    )
    return {
        str(r["parent_id"]): {
            "folders": int(r["folders"] or 0),
            "files": int(r["files"] or 0),
            "bytes": int(r["bytes"] or 0),
            "sessions": int(r["sessions"] or 0),
            "span_start": r.get("span_start"),
            "span_end": r.get("span_end"),
        }
        for r in rows
    }


def _location_entry_dict(
    row: Mapping[str, Any],
    *,
    has_children: bool,
    agg: Mapping[str, Any] | None,
    host_name: str,
) -> dict[str, Any]:
    lid = str(row["id"])
    canonical = str(row.get("uri") or "")
    parsed = urlsplit(canonical)
    is_local = parsed.scheme == "file" and (not parsed.netloc or parsed.netloc.casefold() == host_name)
    data = row.get("data") if isinstance(row.get("data"), Mapping) else {}
    file_count = int((agg or {}).get("files") or data.get("files") or 0)
    folder_count = int((agg or {}).get("folders") or data.get("folders") or 0)
    total_size = int((agg or {}).get("bytes") or data.get("bytes") or data.get("quota_used") or 0)
    has_direct = bool((agg or {}).get("has_direct_children")) if agg and "has_direct_children" in agg else bool(
        agg and (agg.get("files", 0) > 0 or agg.get("folders", 0) > 0)
    )
    is_indexed = bool(has_direct or file_count > 0 or folder_count > 0)
    root_folder = (
        {
            "id": lid,
            "uid": lid,
            "name": str(row.get("title") or lid),
            "uri": canonical,
            "path": "",
            "file_location_id": lid,
            "folder_class_id": None,
            "container": "",
            "inside": "",
            "child_folder_count": folder_count,
            "child_file_count": file_count,
            "total_size": total_size,
            "span": _serialize_span((agg or {}).get("span_start"), (agg or {}).get("span_end")),
            "metadata": {"type": str(row.get("type") or "location")},
        }
        if has_direct
        else None
    )
    return {
        "id": lid,
        "uid": lid,
        "type": "location",
        "name": str(row.get("title") or lid),
        "canonical": canonical,
        "parent": str(row["parent_id"]) if row.get("parent_id") else None,
        "parent_location_id": str(row["parent_id"]) if row.get("parent_id") else None,
        "hostname": parsed.netloc or lid,
        "path": unquote(parsed.path).lstrip("/") or str(row.get("title") or lid),
        "root_path": canonical or str(row.get("title") or lid),
        "server_type_id": "local" if is_local else (parsed.scheme or str(row.get("kind") or "remote")),
        "has_child_locations": has_children,
        "has_root_folder": has_direct,
        "indexable": parsed.scheme in ("file", "smb") and bool(parsed.path),
        "summary": {
            "location_id": lid,
            "file_count": file_count,
            "total_size": total_size,
            "is_indexed": is_indexed,
            "is_processing": False,
        },
        "root_folder": root_folder,
    }


def _file_row_to_entry(
    row: Mapping[str, Any],
    *,
    location_id: str,
    child_agg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    fid = str(row["id"])
    data = row.get("data") if isinstance(row.get("data"), Mapping) else {}
    meta = row.get("meta") if isinstance(row.get("meta"), Mapping) else {}
    rtype = str(row.get("type") or "file")
    is_folder = rtype in FOLDER_TYPES or bool(data.get("is_folder"))
    uri = str(row.get("uri") or meta.get("uri") or "")
    name = str(row.get("title") or PurePosixPath(unquote(urlsplit(uri).path)).name or fid)
    span_lo = _iso_or_none(row.get("span_start"))
    span_hi = _iso_or_none(row.get("span_end")) or span_lo
    span_pair = [span_lo, span_hi] if span_lo and span_hi else None
    gppu_meta: dict[str, Any] = {"type": rtype}
    if span_pair:
        gppu_meta["span"] = span_pair
    for extra_key in (
        "is_archive",
        "archive_format",
        "archive_indexed",
        "archive_index_source",
        "archive_content",
        "archive_error",
        "archive_skipped_reason",
        "recognized_summary",
        "recognized_datasets",
        "recognized_categories",
        "members_files",
        "members_folders",
        "members_bytes",
        "nested_archives",
        "top_entries",
        "unread",
    ):
        if extra_key in data and data[extra_key] is not None:
            gppu_meta[extra_key] = data[extra_key]

    if is_folder:
        has_counts = child_agg is not None
        return {
            "id": fid,
            "uid": fid,
            "type": "folder",
            "name": name,
            "uri": uri,
            "path": str(data.get("rel_path") or name),
            "inside": str(data.get("rel_path") or name),
            "container": "",
            "file_location_id": location_id,
            "folder_class_id": None,
            "child_folder_count": int(child_agg["folders"]) if has_counts else 0,
            "child_file_count": int(child_agg["files"]) if has_counts else 0,
            "total_size": int(child_agg["bytes"]) if has_counts else 0,
            "span": _serialize_span(
                (child_agg or {}).get("span_start") or row.get("span_start"),
                (child_agg or {}).get("span_end") or row.get("span_end"),
            ),
            "processing": False,
            "metadata": gppu_meta,
        }

    ext = PurePosixPath(name).suffix.lstrip(".")
    stem = PurePosixPath(name).stem if ext else name
    raw_size = data.get("size")
    size_int = int(raw_size) if isinstance(raw_size, int) or (isinstance(raw_size, str) and raw_size.isdigit()) else 0
    return {
        "id": fid,
        "uid": fid,
        "type": "file",
        "name": name,
        "file_name": stem,
        "extension": ext,
        "uri": uri,
        "file_size": size_int,
        "size": size_int,
        "file_location_id": location_id,
        "modified_at": _iso_or_none(data.get("modified_at") or row.get("span_end") or row.get("updated")),
        "span": _serialize_span(row.get("span_start"), row.get("span_end")),
        "metadata": gppu_meta,
    }


def _resolve_folder_row(con: Any, folder_id: str) -> dict[str, Any]:
    needle = str(folder_id or "").strip()
    if not needle:
        raise ValueError("folder_id must be non-empty")
    if _is_uuid(needle):
        row = _exec_one(
            con,
            """
            SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                   meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                   data, meta, updated
            FROM ONLY fs.files
            WHERE id = %s::uuid
              AND status IS DISTINCT FROM 'rejected'
              AND (coalesce(flags, 0) & %s) = 0
            """,
            (needle, OUT_OF_SIGHT_MASK),
        )
    else:
        row = _exec_one(
            con,
            """
            SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                   meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                   data, meta, updated
            FROM ONLY fs.files
            WHERE meta->>'uri' = %s
              AND status IS DISTINCT FROM 'rejected'
              AND (coalesce(flags, 0) & %s) = 0
            LIMIT 1
            """,
            (needle, OUT_OF_SIGHT_MASK),
        )
    if row is None:
        raise LookupError(f"folder {needle!r} not found in d26.fs.files")
    return row


def fileindexer_children(
    con: Any,
    *,
    location: str = "",
    folder: str = "",
    view: str = "host",
    host: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Return direct children under the root (`view='host'|'catalog'`), a Location, or a Folder in `d26.fs.*`."""
    host_name = _local_host(host)
    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    children_of: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for r in locs:
        children_of[r.get("parent_id")].append(r)

    if folder:
        frow = _resolve_folder_row(con, folder)
        fid = str(frow["id"])
        owner_loc = _owner_location_id(con, loc_by_id, frow.get("parent_id"))

        frows = _exec_rows(
            con,
            """
            SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                   meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                   data, meta, updated
            FROM ONLY fs.files
            WHERE parent_id = %s::uuid
              AND status IS DISTINCT FROM 'rejected'
              AND (coalesce(flags, 0) & %s) = 0
            ORDER BY (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false)) DESC,
                     title ASC, id ASC
            LIMIT %s
            """,
            (fid, OUT_OF_SIGHT_MASK, list(FOLDER_TYPES), max(1, min(2000, int(limit)))),
        )
        sub_folder_ids = [
            str(r["id"])
            for r in frows
            if str(r.get("type") or "") in FOLDER_TYPES or bool((r.get("data") or {}).get("is_folder"))
        ]
        aggs = _direct_children_agg(con, sub_folder_ids)
        return [
            _file_row_to_entry(r, location_id=owner_loc or fid, child_agg=aggs.get(str(r["id"])))
            for r in frows
        ]

    if location:
        loc_id = _resolve_location_id(loc_by_id, location)
        child_locs = children_of.get(loc_id, [])
        loc_aggs = _subtree_location_aggs(con, loc_by_id, [str(r["id"]) for r in child_locs])
        entries: list[dict[str, Any]] = [
            _location_entry_dict(
                r,
                has_children=bool(children_of.get(str(r["id"]))),
                agg=loc_aggs.get(str(r["id"])),
                host_name=host_name,
            )
            for r in child_locs
        ]
        loc_uris = {str(r.get("uri") or "").rstrip("/") for r in locs if r.get("uri")}
        frows = _exec_rows(
            con,
            """
            SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                   meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                   data, meta, updated
            FROM ONLY fs.files
            WHERE parent_id = %s::uuid
              AND status IS DISTINCT FROM 'rejected'
              AND (coalesce(flags, 0) & %s) = 0
            ORDER BY (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false)) DESC,
                     title ASC, id ASC
            LIMIT %s
            """,
            (loc_id, OUT_OF_SIGHT_MASK, list(FOLDER_TYPES), max(1, min(2000, int(limit)))),
        )
        filtered = [r for r in frows if str(r.get("uri") or "").rstrip("/") not in loc_uris]
        sub_folder_ids = [
            str(r["id"])
            for r in filtered
            if str(r.get("type") or "") in FOLDER_TYPES or bool((r.get("data") or {}).get("is_folder"))
        ]
        sub_aggs = _direct_children_agg(con, sub_folder_ids)
        entries.extend(
            _file_row_to_entry(r, location_id=loc_id, child_agg=sub_aggs.get(str(r["id"])))
            for r in filtered
        )
        return entries

    # Root level: either this host's child locations (`view='host'`) or all top-level catalog roots (`view='catalog'`)
    tops = children_of.get(None, [])
    if view == "host":
        host_uri = f"file://{host_name}"
        host_ids = {str(r["id"]) for r in tops if str(r.get("uri") or "").rstrip("/").casefold() == host_uri}
        selected = [r for hid in host_ids for r in children_of.get(hid, [])] or tops
    else:
        selected = tops

    sel_aggs = _subtree_location_aggs(con, loc_by_id, [str(r["id"]) for r in selected])
    return [
        _location_entry_dict(
            r,
            has_children=bool(children_of.get(str(r["id"]))),
            agg=sel_aggs.get(str(r["id"])),
            host_name=host_name,
        )
        for r in selected
    ]


def fileindexer_location(con: Any, location_id: str, *, host: str | None = None) -> dict[str, Any]:
    """Return one Location row + `details` panel aggregates across its full subtree from `d26.fs.*`."""
    host_name = _local_host(host)
    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    lid = _resolve_location_id(loc_by_id, location_id)
    row = loc_by_id[lid]
    has_children = any(r.get("parent_id") == lid for r in locs)
    desc_ids = sorted(_descendant_location_ids(loc_by_id, lid))
    agg_summary = _subtree_location_aggs(con, loc_by_id, [lid]).get(lid) or {
        "has_direct_children": False,
        "folders": 0,
        "files": 0,
        "bytes": 0,
        "sessions": 0,
        "span_start": None,
        "span_end": None,
    }
    type_rows = _exec_rows(
        con,
        """
        WITH RECURSIVE folder_map AS (
            SELECT id AS node_id, 0 AS depth
            FROM ONLY fs.locations
            WHERE id = ANY(%s::uuid[])
              AND status IS DISTINCT FROM 'rejected'
              AND (coalesce(flags, 0) & %s) = 0
            UNION ALL
            SELECT f.id AS node_id, fm.depth + 1
            FROM ONLY fs.files f
            JOIN folder_map fm ON f.parent_id = fm.node_id
            WHERE fm.depth < 32
              AND (f.type = ANY(%s::text[]) OR coalesce((f.data->>'is_folder')::boolean, false))
              AND f.status IS DISTINCT FROM 'rejected'
              AND (coalesce(f.flags, 0) & %s) = 0
        )
        SELECT coalesce(f.type, 'file') AS kind, count(*)::int AS cnt
        FROM folder_map fm
        JOIN ONLY fs.files f ON f.parent_id = fm.node_id
        WHERE f.status IS DISTINCT FROM 'rejected'
          AND (coalesce(f.flags, 0) & %s) = 0
        GROUP BY 1
        ORDER BY 2 DESC, 1 ASC
        LIMIT 12
        """,
        (desc_ids, OUT_OF_SIGHT_MASK, list(FOLDER_TYPES), OUT_OF_SIGHT_MASK, OUT_OF_SIGHT_MASK),
    )
    entry = _location_entry_dict(row, has_children=has_children, agg=agg_summary, host_name=host_name)
    entry["details"] = {
        "span": _serialize_span(agg_summary["span_start"], agg_summary["span_end"]),
        "folder_count": agg_summary["folders"],
        "file_count": agg_summary["files"],
        "total_size": agg_summary["bytes"],
        "session_count": agg_summary["sessions"],
        "recognized_sets": [f"{r['kind']}  {int(r['cnt']):,}" for r in type_rows],
    }
    return entry


def fileindexer_folder(con: Any, folder_id: str) -> dict[str, Any]:
    """Return one folder entry with direct child counts and resolved owning `file_location_id` from `d26.fs.files`."""
    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    frow = _resolve_folder_row(con, folder_id)
    fid = str(frow["id"])
    owner_loc = _owner_location_id(con, loc_by_id, frow.get("parent_id"))
    aggs = _direct_children_agg(con, [fid])
    return _file_row_to_entry(
        frow,
        location_id=owner_loc or str(frow.get("parent_id") or fid),
        child_agg=aggs.get(fid),
    )


def register_fileindexer_routes(
    app: Any,
    connect: Callable[[], AbstractContextManager[Any]],
    *,
    prefix: str = DEFAULT_ROUTE_PREFIX,
) -> None:
    """Mount the shared FileIndexer API routes onto any FastAPI app over Postgres `d26.fs.*`."""
    from fastapi import HTTPException, Query

    base = "/" + prefix.strip("/")

    @app.get(f"{base}/locations")
    def fi_locations() -> dict[str, Any]:
        with connect() as con:
            return list_fs_locations(con)

    @app.get(f"{base}/stats")
    def fi_stats() -> dict[str, Any]:
        with connect() as con:
            return fileindexer_stats(con)

    @app.get(f"{base}/children")
    def fi_children(
        location: str = "",
        folder: str = "",
        view: str = "host",
        host: str | None = None,
        limit: int = Query(500, ge=1, le=2000),
    ) -> list[dict[str, Any]]:
        try:
            with connect() as con:
                return fileindexer_children(con, location=location, folder=folder, view=view, host=host, limit=limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(f"{base}/location/{{location_id}}")
    def fi_location(location_id: str, host: str | None = None) -> dict[str, Any]:
        try:
            with connect() as con:
                return fileindexer_location(con, location_id, host=host)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(f"{base}/folder")
    def fi_folder(id: str = Query(...)) -> dict[str, Any]:
        try:
            with connect() as con:
                return fileindexer_folder(con, id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc


def build_fileindexer_app(dsn: str, *, prefix: str = DEFAULT_ROUTE_PREFIX) -> Any:
    """Create a standalone FastAPI application serving the shared FileIndexer API over `dsn`."""
    import psycopg
    from fastapi import FastAPI
    from psycopg.rows import dict_row

    app = FastAPI(title="FileIndexer API (d26)")

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(dsn, row_factory=dict_row)

    register_fileindexer_routes(app, connect, prefix=prefix)
    return app


def _hydrate_entry_spans(obj: Any) -> Any:
    if isinstance(obj, list):
        return [_hydrate_entry_spans(x) for x in obj]
    if isinstance(obj, dict):
        out = dict(obj)
        if "span" in out and isinstance(out["span"], Mapping):
            out["span"] = hydrate_span(out["span"])
        if isinstance(out.get("root_folder"), Mapping):
            out["root_folder"] = _hydrate_entry_spans(dict(out["root_folder"]))
        if isinstance(out.get("details"), Mapping):
            out["details"] = _hydrate_entry_spans(dict(out["details"]))
        return out
    return obj


def _normalize_client_url(base_url: str, prefix: str) -> tuple[str, str]:
    """Split `base_url` into `(origin, full_prefix)` so `https://api.karel.in/ld/v1` routes to
    `/ld/v1/fs/indexer` and `https://d26.karel.in` routes to `/api/fs/indexer`."""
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


class D26FileIndexerClient:
    """HTTP client matching `FileIndexerApp`'s API contract over `d26` (`/ld/v1/fs/indexer/*` or `/api/fs/indexer/*`)."""

    def __init__(
        self,
        base_url: str = DEFAULT_D26_API_URL,
        *,
        prefix: str = DEFAULT_ROUTE_PREFIX,
        host: str | None = None,
        timeout: float = 60.0,
        client: Any = None,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self._origin, self.prefix = _normalize_client_url(self.base_url, prefix)
        self.host = _local_host(host)
        self._timeout = timeout
        self._injected = client

    def _get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        if self._injected is not None:
            resp = self._injected.request("GET", path, params=clean_params)
        else:
            import httpx

            with httpx.Client(base_url=self._origin, timeout=self._timeout) as cli:
                resp = cli.request("GET", path, params=clean_params)
        if resp.status_code >= 400:
            raise RuntimeError(f"GET {self._origin}{path}: {resp.status_code} {resp.text[:500]}")
        return resp.json()

    def locations(self) -> list[dict[str, Any]]:
        data = self._get(f"{self.prefix}/locations")
        items = data.get("items") if isinstance(data, Mapping) else data
        return list(items or ())

    def file_indexer_stats(self) -> dict[str, Any]:
        return dict(self._get(f"{self.prefix}/stats"))

    def file_indexer_children(self, location: str = "", folder: str = "", view: str = "host") -> list[dict[str, Any]]:
        rows = self._get(
            f"{self.prefix}/children",
            params={"location": location, "folder": folder, "view": view, "host": self.host},
        )
        return _hydrate_entry_spans(rows)

    def file_indexer_location(self, location_id: str) -> dict[str, Any]:
        row = self._get(f"{self.prefix}/location/{location_id}", params={"host": self.host})
        return _hydrate_entry_spans(row)

    def file_indexer_folder(self, folder_id: str) -> dict[str, Any]:
        row = self._get(f"{self.prefix}/folder", params={"id": folder_id})
        return _hydrate_entry_spans(row)
