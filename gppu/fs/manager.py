"""Shared FileIndexer domain operations, FastAPI router, and HTTP API client (`gppu.fs.manager`).

Mirrors `gppu.sessions.manager` so FileIndexer uses the exact same shared TUI / service / web UI pattern:
- `d26` API mounts `register_fileindexer_routes(app, connect, prefix="/api/fs/indexer")` (or runs standalone
  via `build_fileindexer_app(dsn)`), serving locations, index statistics, hierarchy children, and details over
  Postgres `d26.fs.*` (`fs.locations`, `fs.files`, `fs.instances`, `fs.links`).
- FileIndexer TUI (`CRAP/ld/file_indexer/tui.py`) reads the shared index through `D26FileIndexerClient`
  while local disk indexing stays local via `gppufs`.

All DB helpers accept any DB-API 2.0 connection (`psycopg` or `psycopg2`) and never commit internally.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, NamedTuple
from urllib.parse import unquote, urlsplit

from ..core import INACTIVE, OUT_OF_SIGHT, Shard, ShardUUID
from ..display_hints import (
    apply_display_hints,
    resolve_catalog_group_display,
    resolve_file_display,
    resolve_location_display,
)
from .handlers import is_ignored_folder

_LOG = logging.getLogger(__name__)

DEFAULT_D26_API_URL = "https://api.karel.in/ld/v1"
DEFAULT_ROUTE_PREFIX = "/api/fs/indexer"
DEFAULT_DAGSTER_URL = "https://dagster.karel.in"

FS_ROLLUP_SOFT_TTL_S: float = 300.0
FS_ROLLUP_HARD_TTL_S: float = 1800.0
FS_ROLLUP_RETRY_S: float = 180.0
FS_READ_CACHE_SOFT_TTL_S: float = 360.0
FS_READ_CACHE_HARD_TTL_S: float = 86400.0
FS_IGNORED_CACHE_SOFT_TTL_S: float = 360.0
FS_IGNORED_CACHE_HARD_TTL_S: float = 86400.0
FS_READ_WATERMARK_MIN_AGE_S: float = 15.0
FS_ROLLUP_CACHE_TABLE_KEY: str = "fs_indexer:rollup"
FS_INDEXER_ROLLUP_MV: str = "cache.mv_fs_indexer_rollup"
_FS_INDEXER_MV_ADVISORY_LOCK_KEY: int = 847291043
_FS_ROLLUP_PG_SETTINGS: tuple[tuple[str, str], ...] = (
    ("enable_sort", "off"),
    ("jit", "off"),
    ("work_mem", "512MB"),
    ("max_parallel_workers_per_gather", "4"),
    ("statement_timeout", "300000"),
)
_FS_MV_REFRESH_PG_SETTINGS: tuple[tuple[str, str], ...] = (
    ("enable_sort", "off"),
    ("jit", "off"),
    ("work_mem", "512MB"),
    ("max_parallel_workers_per_gather", "4"),
    ("statement_timeout", "300000"),
    ("lock_timeout", "30000"),
)
_UNSET = object()
_FS_ROLLUP_LOCK = threading.Lock()
_FS_ROLLUP_CACHE: dict[str, dict[str, Any]] = {}
_FS_ROLLUP_INFLIGHT: dict[str, threading.Event] = {}
_FS_MV_REFRESH_INFLIGHT: set[str] = set()
_FS_ROLLUP_ERRORS: dict[str, tuple[float, str]] = {}

_FS_READ_CACHE_LOCK = threading.Lock()
_FS_READ_CACHE: dict[tuple[str, Any], dict[str, Any]] = {}
_FS_READ_INFLIGHT: dict[tuple[str, Any], threading.Event] = {}
_FS_READ_WM_CHECKED: dict[tuple[str, Any], float] = {}
_FS_READ_RENEWING: set[tuple[str, Any]] = set()
_FS_READ_EPOCH: dict[str, int] = {}

INACTIVE_MASK = int(INACTIVE)          # 20: deleted | archived (operational lookups keep hidden/system effect=Full)
OUT_OF_SIGHT_MASK = int(OUT_OF_SIGHT)  # 30: system | deleted | hidden | archived (default UI visibility)
FILE_HIDDEN_MASK = int(INACTIVE) | 2   # 22: system | deleted | archived (keeps status='new' flags=8 files/folders browsable)
FOLDER_TYPES: tuple[str, ...] = ("folder", "repo", "project_folder", "projects", "work", "sessionfolder")


def _visible_file_sql(alias: str = "") -> str:
    """SQL visibility predicate for `fs.files`: hides rejected/deleted/archived/system and explicit non-new hidden rows,
    while keeping `status='new'` (`flags=8`) freshly ingested files and folders visible and traversable."""
    p = f"{alias}." if alias else ""
    return (
        f"{p}status IS DISTINCT FROM 'rejected' "
        f"AND (coalesce({p}flags, 0) & {FILE_HIDDEN_MASK}) = 0 "
        f"AND ({p}status = 'new' OR (coalesce({p}flags, 0) & 8) = 0)"
    )
CATALOG_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("workstation", "group:workstations", "Workstations"),
    ("server", "group:servers", "Servers"),
    ("cloud", "group:clouds", "Clouds"),
)
CATALOG_GROUP_BY_ID: dict[str, tuple[str, str]] = {gid: (cat, label) for cat, gid, label in CATALOG_GROUPS}
_CLOUD_SCHEMES: frozenset[str] = frozenset({
    "m365", "git", "github", "gd", "gdrive", "google",
    "s3", "aws", "az", "azure", "abfs", "abfss", "wasbs",
    "dropbox", "icloud", "gs", "gcs", "box", "b2", "onedrive", "sharepoint",
})
_SERVER_SCHEMES: frozenset[str] = frozenset({
    "smb", "nfs", "sftp", "ssh", "ftp", "openviking", "viking",
})
_PLACEHOLDER_DATES: frozenset[tuple[int, int, int]] = frozenset({
    (1601, 1, 1),
    (1904, 1, 1),
    (1970, 1, 1),
    (1980, 1, 1),
})


def _valid_span_sql(ts_expr: str, type_expr: str) -> str:
    """SQL predicate rejecting epoch-zero placeholders while keeping real 1950+ scanned photos."""
    return (
        f"(({ts_expr}) > '1980-01-02'::timestamptz"
        f" OR ({type_expr} = 'photo' AND ({ts_expr}) >= '1950-01-01'::timestamptz"
        f"     AND (({ts_expr}) AT TIME ZONE 'UTC')::date NOT IN ('1970-01-01'::date, '1980-01-01'::date)))"
    )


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


def _is_valid_span_dt(val: Any, *, is_photo: bool = False) -> bool:
    dt = _parse_iso(val)
    if dt is None:
        return False
    dt_utc = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt
    ymd = (dt_utc.year, dt_utc.month, dt_utc.day)
    if ymd in _PLACEHOLDER_DATES:
        return False
    if is_photo:
        return ymd >= (1950, 1, 1)
    return ymd > (1980, 1, 2)


def _serialize_span(start: Any, end: Any, *, is_photo: bool = False) -> dict[str, str | None] | None:
    lo = _iso_or_none(start) if _is_valid_span_dt(start, is_photo=is_photo) else None
    hi = _iso_or_none(end) if _is_valid_span_dt(end, is_photo=is_photo) else None
    if lo is None and hi is None:
        return None
    if lo is None:
        lo = hi
    if hi is None:
        hi = lo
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


def _sync_provider_for(target_uri: str | None, link_kind: str | None) -> str:
    low = str(target_uri or "").casefold()
    lk = str(link_kind or "").casefold()
    if low.startswith("m365://"):
        return "OneDrive" if "/personal/" in low else "SharePoint"
    if low.startswith("smb://") or lk == "synology_drive":
        return "Synology Drive"
    if low.startswith("obsidian://") or lk == "obsidian_vault":
        return "Obsidian"
    if low.startswith(("google://", "gd://", "gdrive://")) or lk == "google_drive":
        return "Google Drive"
    if low.startswith("dropbox://") or lk == "dropbox":
        return "Dropbox"
    if low.startswith(("git://", "github://")) or lk in ("git", "github"):
        return "Git"
    if low.startswith(("s3://", "aws://")) or lk in ("s3", "aws_s3", "s3_bucket"):
        return "AWS S3"
    if low.startswith(("az://", "azure://", "abfs://", "abfss://", "wasbs://")) or lk in ("azure", "azure_blob", "azure_bucket"):
        return "Azure"
    return str(link_kind or "Cloud")


sync_provider_for = _sync_provider_for


def location_category(row: Mapping[str, Any]) -> str:
    """Classify a top-level Location into `'workstation'`, `'server'`, or `'cloud'`."""
    uri = str(row.get("uri") or row.get("canonical") or (row.get("meta") or {}).get("uri") or "").strip()
    scheme = urlsplit(uri).scheme.casefold() if uri else ""
    kind = str(row.get("kind") or "").strip().casefold()
    data = row.get("data") if isinstance(row.get("data"), Mapping) else {}
    service = str(data.get("service") or "").strip().casefold()

    if (
        scheme in _CLOUD_SCHEMES
        or kind.startswith(("m365_", "git", "github", "google_drive", "dropbox", "s3", "aws_", "azure_", "cloud_"))
        or kind in ("gd", "gdrive", "onedrive", "sharepoint", "s3_bucket", "azure_bucket", "azure_blob")
        or service in ("m365", "google_drive", "dropbox", "github", "git", "aws_s3", "s3", "azure_blob", "azure_bucket", "azure", "onedrive", "sharepoint")
    ):
        return "cloud"
    if (
        scheme in _SERVER_SCHEMES
        or kind.startswith(("smb_", "synology_", "openviking"))
        or kind in ("nas", "server")
        or service in ("synology_drive", "synology_drivesync", "smb", "openviking")
    ):
        return "server"
    return "workstation"


def _load_synced_links(con: Any) -> dict[str, dict[str, Any]]:
    """Load operationally active `synced_to` links from `fs.links`, keyed by source `from_id` location UUID.

    Excludes `deleted | archived` (`INACTIVE_MASK = 20`), respecting `hidden` and `system` (`effect = Full`).
    """
    rows = _exec_rows(
        con,
        """
        SELECT l.from_id::text AS from_id,
               l.to_id::text AS to_id,
               l.kind AS link_kind,
               coalesce(NULLIF(lt.title, ''), NULLIF(lt.meta->>'display_name', ''), lt.meta->>'uri', l.to_id::text) AS to_title,
               coalesce(lt.meta->>'uri', l.data->>'remote_uri') AS to_uri
        FROM ONLY fs.links l
        LEFT JOIN ONLY fs.locations lt ON lt.id = l.to_id
        WHERE l.type = 'synced_to'
          AND l.status IS DISTINCT FROM 'rejected'
          AND (coalesce(l.flags, 0) & %s) = 0
        ORDER BY l.updated DESC, l.id ASC
        """,
        (INACTIVE_MASK,),
    )
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        fid = str(r["from_id"])
        if fid in out:
            continue
        to_uri = str(r.get("to_uri") or "").rstrip("/") or None
        lk = str(r.get("link_kind") or "") or None
        out[fid] = {
            "id": str(r["to_id"]) if r.get("to_id") else None,
            "uri": to_uri,
            "title": str(r.get("to_title") or ""),
            "kind": lk,
            "provider": _sync_provider_for(to_uri, lk),
        }
    return out


def _special_kind_for(row: Mapping[str, Any], synced: Mapping[str, Any] | None = None) -> str:
    """Resolve canonical special-folder / location kind for UI display."""
    kind = str(row.get("kind") or "").strip().casefold()
    rtype = str(row.get("type") or "").strip().casefold()
    data = row.get("data") if isinstance(row.get("data"), Mapping) else {}
    service = str(data.get("service") or "").strip().casefold()
    root_key = str(data.get("root_key") or "").strip().casefold()
    uri = str(row.get("uri") or (row.get("meta") or {}).get("uri") or "").rstrip("/")
    tail = unquote(urlsplit(uri).path).rstrip("/").rsplit("/", 1)[-1].casefold() if uri else ""

    if rtype == "host" or kind == "host":
        return "host"
    if kind == "repos" or root_key == "dev":
        return "dev"
    if kind in (
        "data",
        "drive",
        "home",
        "dev",
        "projects",
        "work",
        "obsidian_vault",
        "sessionfolder",
        "photos",
        "google_drive",
        "dropbox",
        "m365_onedrive",
        "m365_onedrive_service",
        "m365_onedrive_personal",
        "m365_sharepoint",
        "m365_sharepoint_drive",
        "m365_site",
        "m365_tenant",
        "lightroom_catalog",
        "openviking",
        "openviking_root",
        "synology_drive_share",
        "synology_drive_folder",
    ):
        return kind
    if service == "obsidian" or uri.casefold().startswith("obsidian://"):
        return "obsidian_vault"
    if service == "google_drive":
        return "google_drive"
    if service == "dropbox" or uri.casefold().startswith("dropbox://"):
        return "dropbox"
    if data.get("catalog_uri") or service == "lightroom":
        return "photos"
    if root_key == "projects" or tail in ("projects", "projects everlasting"):
        return "projects"
    if root_key == "work" or tail == "work":
        return "work"
    if root_key in ("antigravity", "antigravity_cli"):
        return "sessionfolder"
    if rtype in ("share", "drive", "site"):
        return rtype
    if synced and synced.get("provider"):
        return kind or "local_folder"
    return kind or rtype or "location"


special_kind_for = _special_kind_for


def build_catalog_group_entries(
    group_stats: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build canonical Catalog root group entries (`group:workstations`, `group:servers`, `group:clouds`).

    Shared between `fileindexer_children(view='catalog')` and local `FileIndexerDatabase.children(view='catalog')`.
    """
    entries: list[dict[str, Any]] = []
    for cat_key, group_id, group_title in CATALOG_GROUPS:
        st = group_stats.get(cat_key) or {}
        member_count = int(st.get("member_count") or 0)
        total_files = int(st.get("files") or 0)
        total_folders = int(st.get("folders") or 0)
        total_bytes = int(st.get("bytes") or 0)
        span_val = st.get("span")
        entry: dict[str, Any] = {
            "id": group_id,
            "uid": group_id,
            "type": "group",
            "group_id": cat_key,
            "name": group_title,
            "kind": group_title.casefold(),
            "location_category": cat_key,
            "member_count": member_count,
            "has_child_locations": bool(member_count),
            "indexable": False,
            "span": span_val,
            "summary": {
                "location_id": group_id,
                "file_count": total_files,
                "folder_count": total_folders,
                "total_size": total_bytes,
                "is_indexed": bool(total_files > 0 or total_folders > 0),
                "is_processing": False,
            },
        }
        apply_display_hints(
            entry,
            resolve_catalog_group_display(cat_key, name=group_title, member_count=member_count),
            overwrite_display_name=True,
            overwrite_subtitle=True,
        )
        entries.append(entry)
    return entries


def list_fs_locations(con: Any) -> dict[str, Any]:
    """Return visible `fs.locations` records in LD 0.4.1 shape (`{items: [...]}`) for `gppu.fs.catalog.catalog()`."""
    rows = _load_locations_rows(con)
    synced_map = _load_synced_links(con)
    items: list[dict[str, Any]] = []
    for r in rows:
        lid = str(r["id"])
        meta = dict(r.get("meta") or {})
        if r.get("uri") and not meta.get("uri"):
            meta["uri"] = r["uri"]
        if r.get("title") and not meta.get("display_name"):
            meta["display_name"] = r["title"]
        uri_val = str(meta.get("uri") or r.get("uri") or "").strip() or None
        sync_info = synced_map.get(lid)
        item: dict[str, Any] = {
            "id": lid,
            "parent_id": str(r["parent_id"]) if r.get("parent_id") else None,
            "type": str(r.get("type") or "location"),
            "kind": r.get("kind"),
            "status": str(r.get("status") or "active"),
            "flags": int(r.get("flags") or 0),
            "title": str(r.get("title") or lid),
            "uri": uri_val,
            "location_category": location_category(r),
            "data": dict(r.get("data") or {}),
            "meta": meta,
            "created": _iso_or_none(r.get("created")),
            "updated": _iso_or_none(r.get("updated")),
        }
        if sync_info is not None:
            item["synced_to_id"] = sync_info["id"]
            item["synced_to_uri"] = sync_info["uri"]
            item["sync_provider"] = sync_info["provider"]
        apply_display_hints(
            item,
            resolve_location_display({**item, "special_kind": _special_kind_for(r, sync_info)}),
            overwrite_display_name=True,
            overwrite_subtitle=True,
        )
        items.append(item)
    return {"total": len(items), "items": items}


def _pg_cache_key(con: Any) -> str | None:
    """Derive a stable per-database cache key for real psycopg/psycopg2 connections; None for test doubles."""
    info = getattr(con, "info", None)
    if info is None:
        return None
    dbname = getattr(info, "dbname", None)
    if dbname:
        host = getattr(info, "host", None) or ""
        port = getattr(info, "port", None) or ""
        return f"{host}:{port}/{dbname}"
    dsn_params = getattr(info, "dsn_parameters", None)
    if isinstance(dsn_params, Mapping) and dsn_params.get("dbname"):
        return f"{dsn_params.get('host') or ''}:{dsn_params.get('port') or ''}/{dsn_params['dbname']}"
    return None


def _exec_rows_with_pg_settings(
    con: Any,
    query: str,
    params: Sequence[Any],
    settings: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Run a read-only aggregation query with scoped Postgres planner hints restored immediately afterward."""
    if not settings or _pg_cache_key(con) is None:
        return _exec_rows(con, query, params)

    keys = [k for k, _ in settings]
    vals = [v for _, v in settings]
    autocommit = bool(getattr(con, "autocommit", False))

    if autocommit:
        with con.cursor() as cur:
            cur.execute("BEGIN READ ONLY")
            try:
                cur.execute(
                    "SELECT set_config(k, v, true) FROM unnest(%s::text[], %s::text[]) AS t(k, v)",
                    (keys, vals),
                )
                cur.execute(query, params)
                cols = [d[0] for d in (cur.description or ())]
                rows = [_row_to_dict(r, cols) for r in cur.fetchall()]
            finally:
                cur.execute("ROLLBACK")
            return rows

    with con.cursor() as cur:
        cur.execute(
            "SELECT k, current_setting(k) AS v FROM unnest(%s::text[]) AS t(k)",
            (keys,),
        )
        prev_pairs = cur.fetchall()
        prev_keys = [r["k"] if isinstance(r, Mapping) else r[0] for r in prev_pairs]
        prev_vals = [r["v"] if isinstance(r, Mapping) else r[1] for r in prev_pairs]
        cur.execute(
            "SELECT set_config(k, v, true) FROM unnest(%s::text[], %s::text[]) AS t(k, v)",
            (keys, vals),
        )
        cur.execute(query, params)
        cols = [d[0] for d in (cur.description or ())]
        rows = [_row_to_dict(r, cols) for r in cur.fetchall()]
        cur.execute(
            "SELECT set_config(k, v, true) FROM unnest(%s::text[], %s::text[]) AS t(k, v)",
            (prev_keys, prev_vals),
        )
        return rows


def invalidate_fileindexer_read_caches(cache_key: str | None = None) -> None:
    """Clear in-memory SWR read caches (`locations`, root `children`, `ignored`) for one DB key or all."""
    with _FS_READ_CACHE_LOCK:
        if cache_key is None:
            for k in list(_FS_READ_EPOCH.keys()):
                _FS_READ_EPOCH[k] = _FS_READ_EPOCH.get(k, 0) + 1
            for db_k, _ in list(_FS_READ_CACHE.keys()):
                _FS_READ_EPOCH[db_k] = _FS_READ_EPOCH.get(db_k, 0) + 1
            _FS_READ_CACHE.clear()
            _FS_READ_WM_CHECKED.clear()
        else:
            _FS_READ_EPOCH[cache_key] = _FS_READ_EPOCH.get(cache_key, 0) + 1
            for full_k in [k for k in _FS_READ_CACHE if k[0] == cache_key]:
                _FS_READ_CACHE.pop(full_k, None)
            for full_k in [k for k in _FS_READ_WM_CHECKED if k[0] == cache_key]:
                _FS_READ_WM_CHECKED.pop(full_k, None)


def mark_fileindexer_read_caches_stale(cache_key: str | None = None) -> None:
    """Soft-mark FileIndexer SWR read caches stale so callers keep warm bytes while refreshing async."""
    with _FS_READ_CACHE_LOCK:
        for full_k, entry in _FS_READ_CACHE.items():
            if cache_key is None or full_k[0] == cache_key:
                entry["stale"] = True
        if cache_key is None:
            _FS_READ_WM_CHECKED.clear()
        else:
            for full_k in [k for k in _FS_READ_WM_CHECKED if k[0] == cache_key]:
                _FS_READ_WM_CHECKED.pop(full_k, None)


def touch_fileindexer_read_caches(cache_key: str | None = None, *, hard_ttl_s: float = FS_READ_CACHE_HARD_TTL_S) -> int:
    """Renew monotonic `ts` on non-stale cached FileIndexer entries so keep-warm ticks prevent idle decay."""
    now_m = time.monotonic()
    touched = 0
    with _FS_READ_CACHE_LOCK:
        for full_k, entry in _FS_READ_CACHE.items():
            if cache_key is not None and full_k[0] != cache_key:
                continue
            if entry.get("stale"):
                continue
            if (now_m - float(entry["ts"])) >= hard_ttl_s:
                continue
            entry["ts"] = now_m
            touched += 1
    return touched


def invalidate_fileindexer_cache(cache_key: str | None = None) -> None:
    """Clear in-memory estate-wide `fs.files` rollup snapshots, read caches, and error state (one DB key or all)."""
    with _FS_ROLLUP_LOCK:
        if cache_key is None:
            _FS_ROLLUP_CACHE.clear()
            _FS_ROLLUP_ERRORS.clear()
        else:
            _FS_ROLLUP_CACHE.pop(cache_key, None)
            _FS_ROLLUP_ERRORS.pop(cache_key, None)
    invalidate_fileindexer_read_caches(cache_key)


def _fs_locations_watermark(con: Any) -> tuple[Any, ...] | None:
    """Fast watermark over `fs.locations` + `fs.links(synced_to)` for out-of-band change detection."""
    if _pg_cache_key(con) is None:
        return None
    row = _exec_one(
        con,
        """
        SELECT
            (SELECT max(updated) FROM ONLY fs.locations) AS loc_u,
            (SELECT count(*)::int FROM ONLY fs.locations
              WHERE status IS DISTINCT FROM 'rejected' AND (coalesce(flags, 0) & %s) = 0) AS loc_c,
            (SELECT max(updated) FROM ONLY fs.links WHERE type = 'synced_to') AS sync_u
        """,
        (OUT_OF_SIGHT_MASK,),
    )
    if not row:
        return None
    return (row.get("loc_u"), row.get("loc_c"), row.get("sync_u"))


def _fs_ignored_watermark(con: Any) -> tuple[Any, ...] | None:
    """Sub-millisecond watermark over partial `manual_ignore` indexes on `fs.files` and `fs.locations`."""
    if _pg_cache_key(con) is None:
        return None
    row = _exec_one(
        con,
        """
        SELECT
            (SELECT count(*)::int FROM ONLY fs.files
              WHERE coalesce((data->>'manual_ignore')::boolean, false)
                AND status IS DISTINCT FROM 'rejected'
                AND (coalesce(flags, 0) & %s) = 0
                AND meta->>'uri' IS NOT NULL) AS f_c,
            (SELECT max(updated) FROM ONLY fs.files
              WHERE coalesce((data->>'manual_ignore')::boolean, false)
                AND status IS DISTINCT FROM 'rejected'
                AND (coalesce(flags, 0) & %s) = 0
                AND meta->>'uri' IS NOT NULL) AS f_u,
            (SELECT count(*)::int FROM ONLY fs.locations
              WHERE coalesce((data->>'manual_ignore')::boolean, false)
                AND status IS DISTINCT FROM 'rejected'
                AND (coalesce(flags, 0) & %s) = 0
                AND meta->>'uri' IS NOT NULL) AS l_c,
            (SELECT max(updated) FROM ONLY fs.locations
              WHERE coalesce((data->>'manual_ignore')::boolean, false)
                AND status IS DISTINCT FROM 'rejected'
                AND (coalesce(flags, 0) & %s) = 0
                AND meta->>'uri' IS NOT NULL) AS l_u
        """,
        (INACTIVE_MASK, INACTIVE_MASK, INACTIVE_MASK, INACTIVE_MASK),
    )
    if not row:
        return None
    return (row.get("f_c"), row.get("f_u"), row.get("l_c"), row.get("l_u"))


def _fi_swr_get_or_compute(
    db_key: str,
    entry_key: Any,
    *,
    loader: Callable[[], tuple[tuple[Any, ...] | None, Any]],
    watermark_loader: Callable[[], tuple[Any, ...] | None] | None = None,
    soft_ttl_s: float = FS_READ_CACHE_SOFT_TTL_S,
    hard_ttl_s: float = FS_READ_CACHE_HARD_TTL_S,
    refresh: bool = False,
) -> Any:
    """Thread-safe watermarked SWR cache with single-flight coalescing and non-blocking background refresh."""
    full_key = (db_key, entry_key)
    now_m = time.monotonic()

    bg_task: tuple[threading.Event, int] | None = None
    cached_entry: dict[str, Any] | None = None
    wait_ev: threading.Event | None = None
    own_ev: threading.Event | None = None
    start_epoch = 0

    with _FS_READ_CACHE_LOCK:
        entry = _FS_READ_CACHE.get(full_key)
        cur_epoch = _FS_READ_EPOCH.get(db_key, 0)
        if entry is not None and not refresh:
            age = now_m - float(entry["ts"])
            if not entry.get("stale") and age < soft_ttl_s:
                cached_entry = entry
            elif age < hard_ttl_s:
                cached_entry = entry
                if full_key not in _FS_READ_INFLIGHT:
                    ev = threading.Event()
                    _FS_READ_INFLIGHT[full_key] = ev
                    bg_task = (ev, cur_epoch)
        if cached_entry is None:
            if full_key in _FS_READ_INFLIGHT and not refresh:
                wait_ev = _FS_READ_INFLIGHT[full_key]
            else:
                own_ev = threading.Event()
                _FS_READ_INFLIGHT[full_key] = own_ev
                start_epoch = cur_epoch

    if bg_task is not None and cached_entry is not None:
        bg_ev, bg_epoch = bg_task

        def _bg_refresh() -> None:
            try:
                wm, data = loader()
                done_m = time.monotonic()
                with _FS_READ_CACHE_LOCK:
                    if _FS_READ_EPOCH.get(db_key, 0) == bg_epoch:
                        _FS_READ_CACHE[full_key] = {"ts": done_m, "wm": wm, "stale": False, "data": data}
                        _FS_READ_WM_CHECKED[full_key] = done_m
            except Exception as exc:  # noqa: BLE001 - background thread logs and retries on next read
                _LOG.warning("FileIndexer SWR refresh failed for %r: %s", entry_key, exc)
            finally:
                with _FS_READ_CACHE_LOCK:
                    if _FS_READ_INFLIGHT.get(full_key) is bg_ev:
                        _FS_READ_INFLIGHT.pop(full_key, None)
                bg_ev.set()

        threading.Thread(target=_bg_refresh, daemon=True, name="gppu-fi-swr-bg").start()
        return cached_entry["data"]

    if cached_entry is not None:
        age = now_m - float(cached_entry["ts"])
        if watermark_loader is not None and FS_READ_WATERMARK_MIN_AGE_S <= age < soft_ttl_s:
            should_probe = False
            with _FS_READ_CACHE_LOCK:
                last_chk = _FS_READ_WM_CHECKED.get(full_key, 0.0)
                if (now_m - last_chk) >= FS_READ_WATERMARK_MIN_AGE_S and full_key not in _FS_READ_RENEWING:
                    _FS_READ_WM_CHECKED[full_key] = now_m
                    should_probe = True
            if should_probe:
                try:
                    live_wm = watermark_loader()
                except Exception as exc:  # noqa: BLE001 - best-effort watermark check
                    _LOG.warning("FileIndexer watermark probe failed for %r: %s", entry_key, exc)
                    live_wm = None
                if live_wm is not None and live_wm != cached_entry.get("wm"):
                    with _FS_READ_CACHE_LOCK:
                        start_renew = full_key not in _FS_READ_RENEWING
                        if start_renew:
                            _FS_READ_RENEWING.add(full_key)
                            renew_epoch = _FS_READ_EPOCH.get(db_key, 0)
                    if start_renew:
                        def _wm_renew() -> None:
                            try:
                                wm, data = loader()
                                done_m = time.monotonic()
                                with _FS_READ_CACHE_LOCK:
                                    if _FS_READ_EPOCH.get(db_key, 0) == renew_epoch:
                                        _FS_READ_CACHE[full_key] = {"ts": done_m, "wm": wm, "stale": False, "data": data}
                                        _FS_READ_WM_CHECKED[full_key] = done_m
                            except Exception as exc:  # noqa: BLE001
                                _LOG.warning("FileIndexer watermark renew failed for %r: %s", entry_key, exc)
                            finally:
                                with _FS_READ_CACHE_LOCK:
                                    _FS_READ_RENEWING.discard(full_key)

                        threading.Thread(target=_wm_renew, daemon=True, name="gppu-fi-wm-renew").start()
        return cached_entry["data"]

    if wait_ev is not None:
        wait_ev.wait(timeout=35.0)
        with _FS_READ_CACHE_LOCK:
            entry = _FS_READ_CACHE.get(full_key)
            if entry is not None:
                return entry["data"]
        _, data = loader()
        return data

    assert own_ev is not None
    try:
        wm, data = loader()
        done_m = time.monotonic()
        with _FS_READ_CACHE_LOCK:
            if _FS_READ_EPOCH.get(db_key, 0) == start_epoch:
                _FS_READ_CACHE[full_key] = {"ts": done_m, "wm": wm, "stale": False, "data": data}
                _FS_READ_WM_CHECKED[full_key] = done_m
        return data
    finally:
        with _FS_READ_CACHE_LOCK:
            if _FS_READ_INFLIGHT.get(full_key) is own_ev:
                _FS_READ_INFLIGHT.pop(full_key, None)
        own_ev.set()


class _RollupResult(NamedTuple):
    rollup: dict[str, Any]
    cached_at: str | None
    stale: bool
    refreshing: bool
    refresh_error: str | None


def _epoch_to_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()


def _format_rollup_error(exc: BaseException) -> str:
    msg = str(exc)
    first_line = msg.splitlines()[0] if msg else ""
    return f"{type(exc).__name__}: {first_line}" if first_line else type(exc).__name__


def _is_readonly_conn(con: Any) -> bool:
    if bool(getattr(con, "read_only", False)) or bool(getattr(con, "readonly", False)):
        return True
    info = getattr(con, "info", None)
    param_status = getattr(info, "parameter_status", None) if info is not None else None
    if callable(param_status):
        try:
            if (
                param_status("transaction_read_only") == "on"
                or param_status("default_transaction_read_only") == "on"
            ):
                return True
        except Exception:  # noqa: BLE001 - best-effort driver introspection
            pass
    return False


def _dt_utc_sort_key(val: Any) -> datetime | None:
    dt = _parse_iso(val)
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _min_ts(cur: Any, cand: Any) -> Any:
    cand_k = _dt_utc_sort_key(cand)
    if cand_k is None:
        return cur
    cur_k = _dt_utc_sort_key(cur)
    if cur_k is None or cand_k < cur_k:
        return cand
    return cur


def _max_ts(cur: Any, cand: Any) -> Any:
    cand_k = _dt_utc_sort_key(cand)
    if cand_k is None:
        return cur
    cur_k = _dt_utc_sort_key(cur)
    if cur_k is None or cand_k > cur_k:
        return cand
    return cur


def _serialize_rollup_payload(rollup: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a computed `fs.files` rollup into a JSON-safe snapshot dict."""
    agg_rows: list[dict[str, Any]] = []
    has_enriched_rows = False
    for r in rollup.get("agg_rows") or ():
        entry: dict[str, Any] = {
            "root_host": str(r.get("root_host") or ""),
            "location_uri": str(r.get("location_uri") or ""),
            "s1_share": str(r.get("s1_share") or ""),
            "nodes": int(r.get("nodes") or 0),
            "files": int(r.get("files") or 0),
            "bytes": int(r.get("bytes") or 0),
            "last_updated": _iso_or_none(r.get("last_updated")),
        }
        if "vis_files" in r or "vis_folders" in r:
            has_enriched_rows = True
            entry["vis_folders"] = int(r.get("vis_folders") or 0)
            entry["vis_files"] = int(r.get("vis_files") or 0)
            entry["vis_bytes"] = int(r.get("vis_bytes") or 0)
            entry["vis_sessions"] = int(r.get("vis_sessions") or 0)
            entry["first_modified"] = _iso_or_none(r.get("first_modified"))
            entry["last_modified"] = _iso_or_none(r.get("last_modified"))
            raw_tc = r.get("type_counts")
            if isinstance(raw_tc, Mapping):
                entry["type_counts"] = {
                    str(k): int(v)
                    for k, v in raw_tc.items()
                    if k and int(v or 0) > 0
                }
            else:
                entry["type_counts"] = {}
        agg_rows.append(entry)
    st = rollup.get("stats") or {}
    enriched = bool(rollup.get("enriched")) or has_enriched_rows
    out: dict[str, Any] = {
        "agg_rows": agg_rows,
        "stats": {
            "folders": int(st.get("folders") or 0),
            "files": int(st.get("files") or 0),
            "bytes": int(st.get("bytes") or 0),
            "notes": int(st.get("notes") or 0),
            "sessions": int(st.get("sessions") or 0),
            "first_modified": _iso_or_none(st.get("first_modified")),
            "last_modified": _iso_or_none(st.get("last_modified")),
            "last_seen": _iso_or_none(st.get("last_seen")),
        },
    }
    if enriched:
        out["enriched"] = True
    return out


def _deserialize_rollup_payload(raw: Any) -> dict[str, Any] | None:
    """Validate and hydrate a persisted JSON rollup payload from `cache.ld_table_stats`."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, Mapping):
        return None
    agg = raw.get("agg_rows")
    st = raw.get("stats")
    if not isinstance(agg, list) or not isinstance(st, Mapping):
        return None
    if not all(k in st for k in ("folders", "files", "bytes", "notes", "sessions")):
        return None
    return _serialize_rollup_payload(raw)


def _load_persisted_fs_rollup(con: Any) -> tuple[dict[str, Any], float] | None:
    """Read the persisted `fs.files` rollup snapshot from `cache.ld_table_stats` when present."""
    if _pg_cache_key(con) is None:
        return None
    cap = _exec_one(
        con,
        """
        SELECT to_regclass('cache.ld_table_stats') IS NOT NULL AS has_table,
               CASE WHEN to_regclass('cache.ld_table_stats') IS NOT NULL
                    THEN has_table_privilege('cache.ld_table_stats', 'SELECT')
                    ELSE false
               END AS can_read
        """,
    )
    if not cap or not cap.get("has_table") or not cap.get("can_read"):
        return None
    row = _exec_one(
        con,
        """
        SELECT stats_json,
               extract(epoch FROM updated_at)::double precision AS updated_epoch
        FROM cache.ld_table_stats
        WHERE table_name = %s
        """,
        (FS_ROLLUP_CACHE_TABLE_KEY,),
    )
    if not row or row.get("stats_json") is None or row.get("updated_epoch") is None:
        return None
    payload = _deserialize_rollup_payload(row["stats_json"])
    if payload is None:
        _LOG.warning("Ignoring malformed persisted FileIndexer rollup in cache.ld_table_stats")
        return None
    return payload, float(row["updated_epoch"])


def _save_persisted_fs_rollup(
    con: Any,
    rollup: Mapping[str, Any],
    updated_epoch: float,
    *,
    commit_if_needed: bool = False,
) -> bool:
    """Persist the `fs.files` rollup snapshot into `cache.ld_table_stats` if writable and present."""
    if _pg_cache_key(con) is None or _is_readonly_conn(con):
        return False
    cap = _exec_one(
        con,
        """
        SELECT to_regclass('cache.ld_table_stats') IS NOT NULL AS has_table,
               current_setting('transaction_read_only') = 'on' AS is_ro,
               CASE WHEN to_regclass('cache.ld_table_stats') IS NOT NULL
                    THEN has_table_privilege('cache.ld_table_stats', 'INSERT, UPDATE')
                    ELSE false
               END AS can_write
        """,
    )
    if not cap or not cap.get("has_table") or cap.get("is_ro") or not cap.get("can_write"):
        return False

    payload_json = json.dumps(_serialize_rollup_payload(rollup))
    autocommit = bool(getattr(con, "autocommit", False))
    use_savepoint = not autocommit and not commit_if_needed
    upsert_sql = """
        INSERT INTO cache.ld_table_stats AS s (
            table_name, approved, proposed, strict_rejected, stats_json, updated_at
        )
        VALUES (%s, 0, 0, 0, %s::jsonb, to_timestamp(%s))
        ON CONFLICT (table_name) DO UPDATE
            SET stats_json = EXCLUDED.stats_json,
                updated_at = EXCLUDED.updated_at
        WHERE s.updated_at <= EXCLUDED.updated_at
    """
    with con.cursor() as cur:
        if use_savepoint:
            cur.execute("SAVEPOINT _gppu_fs_rollup_save")
        try:
            cur.execute(upsert_sql, (FS_ROLLUP_CACHE_TABLE_KEY, payload_json, float(updated_epoch)))
            if use_savepoint:
                cur.execute("RELEASE SAVEPOINT _gppu_fs_rollup_save")
        except Exception:
            if use_savepoint:
                cur.execute("ROLLBACK TO SAVEPOINT _gppu_fs_rollup_save")
            raise
    if commit_if_needed and not autocommit:
        commit_fn = getattr(con, "commit", None)
        if callable(commit_fn):
            commit_fn()
    return True


def _has_populated_fs_indexer_mv(con: Any) -> bool:
    """Return True iff `cache.mv_fs_indexer_rollup` exists and is populated on a real Postgres connection."""
    if _pg_cache_key(con) is None:
        return False
    row = _exec_one(
        con,
        """
        SELECT c.relispopulated AS is_populated
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'cache'
          AND c.relname = 'mv_fs_indexer_rollup'
          AND c.relkind = 'm'
        """,
    )
    return bool(row and row.get("is_populated"))


def _query_fs_files_rollup_from_mv(con: Any) -> list[dict[str, Any]]:
    """Read pre-aggregated FileIndexer rollup buckets from `cache.mv_fs_indexer_rollup` (<1ms, zero locks)."""
    return _exec_rows(
        con,
        f"""
        SELECT root_host, location_uri, s1_share, has_uri, disp_type,
               nodes, files, bytes, last_updated,
               vis_folders, vis_files, vis_bytes, vis_notes, vis_sessions,
               first_modified, last_modified, vis_last_seen
        FROM {FS_INDEXER_ROLLUP_MV}
        """,
    )


def _refresh_fs_indexer_mv_concurrently(con: Any) -> bool:
    """Run lock-free `REFRESH MATERIALIZED VIEW CONCURRENTLY cache.mv_fs_indexer_rollup` under a non-blocking advisory lock.

    Returns True if this caller acquired the advisory lock and completed the refresh, False if another
    worker (e.g. Dagster or sibling request) already holds the refresh lock.
    """
    lock_row = _exec_one(con, "SELECT pg_try_advisory_lock(%s) AS locked", (_FS_INDEXER_MV_ADVISORY_LOCK_KEY,))
    if not lock_row or not lock_row.get("locked"):
        return False
    keys = [k for k, _ in _FS_MV_REFRESH_PG_SETTINGS]
    vals = [v for _, v in _FS_MV_REFRESH_PG_SETTINGS]
    prev_keys: list[str] = []
    prev_vals: list[str] = []
    try:
        with con.cursor() as cur:
            cur.execute(
                "SELECT k, current_setting(k) AS v FROM unnest(%s::text[]) AS t(k)",
                (keys,),
            )
            prev_pairs = cur.fetchall()
            prev_keys = [r["k"] if isinstance(r, Mapping) else r[0] for r in prev_pairs]
            prev_vals = [r["v"] if isinstance(r, Mapping) else r[1] for r in prev_pairs]
            cur.execute(
                "SELECT set_config(k, v, false) FROM unnest(%s::text[], %s::text[]) AS t(k, v)",
                (keys, vals),
            )
            cur.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {FS_INDEXER_ROLLUP_MV}")
            cur.execute(f"ANALYZE {FS_INDEXER_ROLLUP_MV}")
        if not bool(getattr(con, "autocommit", False)):
            commit_fn = getattr(con, "commit", None)
            if callable(commit_fn):
                commit_fn()
        return True
    finally:
        if prev_keys:
            try:
                with con.cursor() as cur:
                    cur.execute(
                        "SELECT set_config(k, v, false) FROM unnest(%s::text[], %s::text[]) AS t(k, v)",
                        (prev_keys, prev_vals),
                    )
            except Exception:  # noqa: BLE001 - best-effort GUC restore on error path
                pass
        try:
            _exec_one(con, "SELECT pg_advisory_unlock(%s)", (_FS_INDEXER_MV_ADVISORY_LOCK_KEY,))
        except Exception:  # noqa: BLE001 - session disconnect auto-releases advisory lock
            pass


def _trigger_fs_indexer_mv_refresh_async(
    key: str,
    refresh_connect: Callable[[], AbstractContextManager[Any]],
) -> bool:
    """Spawn at most one background thread per database to refresh `cache.mv_fs_indexer_rollup` CONCURRENTLY."""
    with _FS_ROLLUP_LOCK:
        if key in _FS_MV_REFRESH_INFLIGHT:
            return True
        _FS_MV_REFRESH_INFLIGHT.add(key)

    def _bg_mv_refresh() -> None:
        try:
            with refresh_connect() as bg_con:
                _refresh_fs_indexer_mv_concurrently(bg_con)
                refreshed_wall = round(time.time(), 3)
                fresh = _query_fs_files_rollup(bg_con, use_mv=True)
                save_err: str | None = None
                try:
                    _save_persisted_fs_rollup(bg_con, fresh, refreshed_wall, commit_if_needed=True)
                except Exception as save_exc:  # noqa: BLE001 - surface persistence error without hiding it
                    save_err = _format_rollup_error(save_exc)
                    _LOG.warning("FileIndexer MV rollup persist failed for %s: %s", key, save_err)
            with _FS_ROLLUP_LOCK:
                cur = _FS_ROLLUP_CACHE.get(key)
                if cur is None or float(cur["cached_at"]) <= refreshed_wall:
                    _FS_ROLLUP_CACHE[key] = {"cached_at": refreshed_wall, "data": fresh}
                if save_err is not None:
                    _FS_ROLLUP_ERRORS[key] = (time.time(), save_err)
                else:
                    _FS_ROLLUP_ERRORS.pop(key, None)
        except Exception as exc:  # noqa: BLE001 - background thread cannot raise into caller
            err_msg = _format_rollup_error(exc)
            with _FS_ROLLUP_LOCK:
                _FS_ROLLUP_ERRORS[key] = (time.time(), err_msg)
            _LOG.warning("FileIndexer concurrent MV refresh failed for %s: %s", key, err_msg)
        finally:
            with _FS_ROLLUP_LOCK:
                _FS_MV_REFRESH_INFLIGHT.discard(key)

    threading.Thread(target=_bg_mv_refresh, daemon=True, name="gppu-fs-mv-refresh").start()
    return True


def _query_fs_files_rollup(con: Any, *, use_mv: bool = True) -> dict[str, Any]:
    """Fetch estate-wide `fs.files` rollup buckets (from `cache.mv_fs_indexer_rollup` when populated, else single-detoast scan)."""
    if use_mv and _has_populated_fs_indexer_mv(con):
        raw_rows = _query_fs_files_rollup_from_mv(con)
    else:
        raw_rows = _exec_rows_with_pg_settings(
            con,
            """
            WITH base AS (
                SELECT CASE WHEN m.uri IS NULL OR m.uri = '' THEN ''
                            ELSE split_part(m.uri, '/', 1) || '//' || split_part(m.uri, '/', 3) END AS root_host,
                       coalesce(m.location_uri, '') AS location_uri,
                       CASE WHEN m.uri IS NOT NULL AND starts_with(m.uri, 'smb://s1.karel.in/')
                            THEN split_part(substring(m.uri FROM 19), '/', 1)
                            ELSE '' END AS s1_share,
                       (coalesce(m.uri, '') <> '') AS has_uri,
                       CASE WHEN s.type = 'photo' AND lower(coalesce(s.kind, '')) = 'lrc_video' THEN 'video'
                            ELSE coalesce(s.type, 'file') END AS disp_type,
                       (s.type <> ALL(%s::text[]) AND NOT coalesce(d.is_folder::boolean, false)) AS is_file,
                       CASE WHEN d.size IS NOT NULL AND d.size ~ '^[0-9]+$'
                            THEN d.size::bigint ELSE 0::bigint END AS sz,
                       ((coalesce(s.flags, 0) & 2) = 0
                        AND (s.status = 'new' OR (coalesce(s.flags, 0) & 8) = 0)
                        AND NOT coalesce(d.manual_ignore::boolean, false)) AS is_vis,
                       s.type,
                       lower(s.span) AS span_lo,
                       coalesce(upper(s.span), lower(s.span)) AS span_hi,
                       s.updated
                FROM ONLY fs.files s
                CROSS JOIN LATERAL jsonb_to_record(s.meta) AS m(uri text, location_uri text)
                CROSS JOIN LATERAL jsonb_to_record(s.data) AS d(size text, is_folder text, manual_ignore text)
                WHERE s.status IS DISTINCT FROM 'rejected'
                  AND (coalesce(s.flags, 0) & %s) = 0
            )
            SELECT root_host, location_uri, s1_share, has_uri, disp_type,
                   count(*)::bigint AS nodes,
                   count(*) FILTER (WHERE is_file)::bigint AS files,
                   coalesce(sum(sz) FILTER (WHERE is_file), 0)::bigint AS bytes,
                   max(updated) AS last_updated,
                   count(*) FILTER (WHERE is_vis AND NOT is_file)::bigint AS vis_folders,
                   count(*) FILTER (WHERE is_vis AND is_file)::bigint AS vis_files,
                   coalesce(sum(sz) FILTER (WHERE is_vis AND is_file), 0)::bigint AS vis_bytes,
                   count(*) FILTER (WHERE is_vis AND type = 'markdown')::bigint AS vis_notes,
                   count(*) FILTER (WHERE is_vis AND type = 'session')::bigint AS vis_sessions,
                   min(span_lo) FILTER (WHERE is_vis AND """ + _valid_span_sql("span_lo", "type") + """) AS first_modified,
                   max(span_hi) FILTER (WHERE is_vis AND """ + _valid_span_sql("span_hi", "type") + """) AS last_modified,
                   max(updated) FILTER (WHERE is_vis) AS vis_last_seen
            FROM base
            GROUP BY 1, 2, 3, 4, 5
            """,
            (list(FOLDER_TYPES), INACTIVE_MASK),
            _FS_ROLLUP_PG_SETTINGS,
        )

    agg_by_bucket: dict[tuple[str, str, str], dict[str, Any]] = {}
    vis_folders = 0
    vis_files = 0
    vis_bytes = 0
    vis_notes = 0
    vis_sessions = 0
    first_modified: Any = None
    last_modified: Any = None
    vis_last_seen: Any = None

    for r in raw_rows:
        vf = int(r.get("vis_folders") or 0)
        vfi = int(r.get("vis_files") or 0)
        vb = int(r.get("vis_bytes") or 0)
        vn = int(r.get("vis_notes") or 0)
        vs = int(r.get("vis_sessions") or 0)
        fm = r.get("first_modified")
        lm = r.get("last_modified")
        ls = r.get("vis_last_seen")
        disp_type = str(r.get("disp_type") or "")

        if r.get("has_uri", True):
            rh = str(r.get("root_host") or "")
            lu = str(r.get("location_uri") or "")
            sh = str(r.get("s1_share") or "")
            bkey = (rh, lu, sh)
            cur = agg_by_bucket.get(bkey)
            if cur is None:
                cur = {
                    "root_host": rh,
                    "location_uri": lu,
                    "s1_share": sh,
                    "nodes": 0,
                    "files": 0,
                    "bytes": 0,
                    "last_updated": None,
                    "vis_folders": 0,
                    "vis_files": 0,
                    "vis_bytes": 0,
                    "vis_sessions": 0,
                    "first_modified": None,
                    "last_modified": None,
                    "type_counts": {},
                }
                agg_by_bucket[bkey] = cur
            cur["nodes"] += int(r.get("nodes") or 0)
            cur["files"] += int(r.get("files") or 0)
            cur["bytes"] += int(r.get("bytes") or 0)
            cur["last_updated"] = _max_ts(cur["last_updated"], r.get("last_updated"))
            cur["vis_folders"] += vf
            cur["vis_files"] += vfi
            cur["vis_bytes"] += vb
            cur["vis_sessions"] += vs
            cur["first_modified"] = _min_ts(cur["first_modified"], fm)
            cur["last_modified"] = _max_ts(cur["last_modified"], lm)
            vis_cnt = vf + vfi
            if disp_type and vis_cnt > 0:
                cur["type_counts"][disp_type] = int(cur["type_counts"].get(disp_type, 0)) + vis_cnt

        vis_folders += vf
        vis_files += vfi
        vis_bytes += vb
        vis_notes += vn
        vis_sessions += vs
        first_modified = _min_ts(first_modified, fm)
        last_modified = _max_ts(last_modified, lm)
        vis_last_seen = _max_ts(vis_last_seen, ls)

    return {
        "enriched": True,
        "agg_rows": list(agg_by_bucket.values()),
        "stats": {
            "folders": vis_folders,
            "files": vis_files,
            "bytes": vis_bytes,
            "notes": vis_notes,
            "sessions": vis_sessions,
            "first_modified": first_modified,
            "last_modified": last_modified,
            "last_seen": vis_last_seen,
        },
    }


def _get_fs_files_rollup_with_meta(
    con: Any,
    *,
    refresh: bool = False,
    cache_key: Any = _UNSET,
    soft_ttl_s: float = FS_ROLLUP_SOFT_TTL_S,
    hard_ttl_s: float | None = None,
    refresh_connect: Callable[[], AbstractContextManager[Any]] | None = None,
    retry_s: float = FS_ROLLUP_RETRY_S,
) -> _RollupResult:
    """Fetch estate-wide `fs.files` rollup with persistent `cache.ld_table_stats` backing and SWR refresh."""
    key = _pg_cache_key(con) if cache_key is _UNSET else cache_key
    if not key or soft_ttl_s <= 0:
        fresh = _query_fs_files_rollup(con)
        return _RollupResult(fresh, _epoch_to_iso(time.time()), False, False, None)

    now_wall = time.time()
    with _FS_ROLLUP_LOCK:
        entry = _FS_ROLLUP_CACHE.get(key)
        err_rec = _FS_ROLLUP_ERRORS.get(key)
        err_text = err_rec[1] if err_rec is not None else None
        inflight = (key in _FS_ROLLUP_INFLIGHT) or (key in _FS_MV_REFRESH_INFLIGHT)

    if entry is not None and not refresh:
        age = max(0.0, now_wall - float(entry["cached_at"]))
        if age < soft_ttl_s:
            return _RollupResult(entry["data"], _epoch_to_iso(entry["cached_at"]), False, inflight, err_text)

    if _has_populated_fs_indexer_mv(con):
        started_wall = round(time.time(), 3)
        fresh = _query_fs_files_rollup(con, use_mv=True)
        save_err: str | None = None
        try:
            _save_persisted_fs_rollup(con, fresh, started_wall, commit_if_needed=False)
        except Exception as save_exc:  # noqa: BLE001 - surface persistence error without aborting caller
            save_err = _format_rollup_error(save_exc)
            _LOG.warning("FileIndexer MV rollup persist failed for %s: %s", key, save_err)
        mv_refreshing = False
        if refresh and refresh_connect is not None and not _is_readonly_conn(con):
            mv_refreshing = _trigger_fs_indexer_mv_refresh_async(key, refresh_connect)
        with _FS_ROLLUP_LOCK:
            cur = _FS_ROLLUP_CACHE.get(key)
            if cur is None or float(cur["cached_at"]) <= started_wall:
                _FS_ROLLUP_CACHE[key] = {"cached_at": started_wall, "data": fresh}
            if save_err is not None:
                _FS_ROLLUP_ERRORS[key] = (time.time(), save_err)
                final_mv_err: str | None = save_err
            elif not mv_refreshing and key not in _FS_MV_REFRESH_INFLIGHT:
                _FS_ROLLUP_ERRORS.pop(key, None)
                final_mv_err = None
            else:
                cur_err = _FS_ROLLUP_ERRORS.get(key)
                final_mv_err = cur_err[1] if cur_err is not None else None
            is_mv_inflight = mv_refreshing or (key in _FS_MV_REFRESH_INFLIGHT)
        return _RollupResult(fresh, _epoch_to_iso(started_wall), False, is_mv_inflight, final_mv_err)

    if entry is None and not refresh:
        persisted = _load_persisted_fs_rollup(con)
        if persisted is not None:
            persisted_data, persisted_epoch = persisted
            with _FS_ROLLUP_LOCK:
                cur = _FS_ROLLUP_CACHE.get(key)
                if cur is None or float(cur["cached_at"]) < persisted_epoch:
                    _FS_ROLLUP_CACHE[key] = {"cached_at": persisted_epoch, "data": persisted_data}
                entry = _FS_ROLLUP_CACHE[key]
                err_rec = _FS_ROLLUP_ERRORS.get(key)
                err_text = err_rec[1] if err_rec is not None else None
                inflight = key in _FS_ROLLUP_INFLIGHT
            age = max(0.0, time.time() - float(entry["cached_at"]))
            if age < soft_ttl_s:
                return _RollupResult(entry["data"], _epoch_to_iso(entry["cached_at"]), False, inflight, err_text)

    bg_ev: threading.Event | None = None
    cached_entry: dict[str, Any] | None = None
    wait_ev: threading.Event | None = None
    own_ev: threading.Event | None = None
    final_err_text: str | None = None

    with _FS_ROLLUP_LOCK:
        now_wall = time.time()
        entry = _FS_ROLLUP_CACHE.get(key)
        err_rec = _FS_ROLLUP_ERRORS.get(key)
        final_err_text = err_rec[1] if err_rec is not None else None
        if entry is not None and not refresh:
            age = max(0.0, now_wall - float(entry["cached_at"]))
            if age < soft_ttl_s:
                return _RollupResult(
                    entry["data"],
                    _epoch_to_iso(entry["cached_at"]),
                    False,
                    key in _FS_ROLLUP_INFLIGHT,
                    final_err_text,
                )
            can_swr = refresh_connect is not None and (hard_ttl_s is None or age < hard_ttl_s)
            if can_swr:
                cached_entry = entry
                if key in _FS_ROLLUP_INFLIGHT:
                    return _RollupResult(
                        entry["data"],
                        _epoch_to_iso(entry["cached_at"]),
                        True,
                        True,
                        final_err_text,
                    )
                if err_rec is not None and (now_wall - err_rec[0]) < retry_s:
                    return _RollupResult(
                        entry["data"],
                        _epoch_to_iso(entry["cached_at"]),
                        True,
                        False,
                        final_err_text,
                    )
                bg_ev = threading.Event()
                _FS_ROLLUP_INFLIGHT[key] = bg_ev
        if cached_entry is None:
            existing_ev = _FS_ROLLUP_INFLIGHT.get(key)
            if existing_ev is not None and not refresh:
                wait_ev = existing_ev
            else:
                own_ev = threading.Event()
                _FS_ROLLUP_INFLIGHT[key] = own_ev

    if cached_entry is not None and bg_ev is not None and refresh_connect is not None:
        def _bg_refresh() -> None:
            started_wall = round(time.time(), 3)
            try:
                with refresh_connect() as bg_con:
                    fresh = _query_fs_files_rollup(bg_con)
                    save_err: str | None = None
                    try:
                        _save_persisted_fs_rollup(bg_con, fresh, started_wall, commit_if_needed=True)
                    except Exception as save_exc:  # noqa: BLE001 - surface persistence error without hiding it
                        save_err = _format_rollup_error(save_exc)
                        _LOG.warning("FileIndexer rollup persist failed for %s: %s", key, save_err)
                with _FS_ROLLUP_LOCK:
                    cur = _FS_ROLLUP_CACHE.get(key)
                    if cur is None or float(cur["cached_at"]) <= started_wall:
                        _FS_ROLLUP_CACHE[key] = {"cached_at": started_wall, "data": fresh}
                    if save_err is not None:
                        _FS_ROLLUP_ERRORS[key] = (time.time(), save_err)
                    else:
                        _FS_ROLLUP_ERRORS.pop(key, None)
                    if _FS_ROLLUP_INFLIGHT.get(key) is bg_ev:
                        _FS_ROLLUP_INFLIGHT.pop(key, None)
            except Exception as exc:  # noqa: BLE001 - background thread cannot raise into caller
                err_msg = _format_rollup_error(exc)
                with _FS_ROLLUP_LOCK:
                    _FS_ROLLUP_ERRORS[key] = (time.time(), err_msg)
                    if _FS_ROLLUP_INFLIGHT.get(key) is bg_ev:
                        _FS_ROLLUP_INFLIGHT.pop(key, None)
                _LOG.warning("FileIndexer SWR rollup refresh failed for %s: %s", key, err_msg)
            finally:
                with _FS_ROLLUP_LOCK:
                    if _FS_ROLLUP_INFLIGHT.get(key) is bg_ev:
                        _FS_ROLLUP_INFLIGHT.pop(key, None)
                bg_ev.set()

        threading.Thread(target=_bg_refresh, daemon=True, name="gppu-fs-rollup-swr").start()
        return _RollupResult(
            cached_entry["data"],
            _epoch_to_iso(cached_entry["cached_at"]),
            True,
            True,
            final_err_text,
        )

    if wait_ev is not None:
        wait_ev.wait(timeout=305.0)
        with _FS_ROLLUP_LOCK:
            entry = _FS_ROLLUP_CACHE.get(key)
            err_rec = _FS_ROLLUP_ERRORS.get(key)
            err_text = err_rec[1] if err_rec is not None else None
            if entry is not None:
                age = max(0.0, time.time() - float(entry["cached_at"]))
                return _RollupResult(
                    entry["data"],
                    _epoch_to_iso(entry["cached_at"]),
                    age >= soft_ttl_s,
                    key in _FS_ROLLUP_INFLIGHT,
                    err_text,
                )
        started_wall = round(time.time(), 3)
        fresh = _query_fs_files_rollup(con)
        save_err = None
        try:
            _save_persisted_fs_rollup(con, fresh, started_wall, commit_if_needed=False)
        except Exception as save_exc:  # noqa: BLE001 - surface persistence error without aborting caller
            save_err = _format_rollup_error(save_exc)
            _LOG.warning("FileIndexer rollup persist failed for %s: %s", key, save_err)
        with _FS_ROLLUP_LOCK:
            cur = _FS_ROLLUP_CACHE.get(key)
            if cur is None or float(cur["cached_at"]) <= started_wall:
                _FS_ROLLUP_CACHE[key] = {"cached_at": started_wall, "data": fresh}
            if save_err is not None:
                _FS_ROLLUP_ERRORS[key] = (time.time(), save_err)
            else:
                _FS_ROLLUP_ERRORS.pop(key, None)
        return _RollupResult(fresh, _epoch_to_iso(started_wall), False, False, save_err)

    assert own_ev is not None
    started_wall = round(time.time(), 3)
    try:
        fresh = _query_fs_files_rollup(con)
        save_err = None
        try:
            _save_persisted_fs_rollup(con, fresh, started_wall, commit_if_needed=False)
        except Exception as save_exc:  # noqa: BLE001 - surface persistence error without aborting caller
            save_err = _format_rollup_error(save_exc)
            _LOG.warning("FileIndexer rollup persist failed for %s: %s", key, save_err)
        with _FS_ROLLUP_LOCK:
            cur = _FS_ROLLUP_CACHE.get(key)
            if cur is None or float(cur["cached_at"]) <= started_wall:
                _FS_ROLLUP_CACHE[key] = {"cached_at": started_wall, "data": fresh}
            if save_err is not None:
                _FS_ROLLUP_ERRORS[key] = (time.time(), save_err)
            else:
                _FS_ROLLUP_ERRORS.pop(key, None)
        return _RollupResult(fresh, _epoch_to_iso(started_wall), False, False, save_err)
    finally:
        with _FS_ROLLUP_LOCK:
            if _FS_ROLLUP_INFLIGHT.get(key) is own_ev:
                _FS_ROLLUP_INFLIGHT.pop(key, None)
        own_ev.set()


def _get_fs_files_rollup(
    con: Any,
    *,
    refresh: bool = False,
    cache_key: Any = _UNSET,
    soft_ttl_s: float = FS_ROLLUP_SOFT_TTL_S,
    hard_ttl_s: float | None = None,
    refresh_connect: Callable[[], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
    """Fetch estate-wide `fs.files` rollup with stampede-protected SWR + persistent caching per database."""
    return _get_fs_files_rollup_with_meta(
        con,
        refresh=refresh,
        cache_key=cache_key,
        soft_ttl_s=soft_ttl_s,
        hard_ttl_s=hard_ttl_s,
        refresh_connect=refresh_connect,
    ).rollup


def fileindexer_stats(
    con: Any,
    *,
    refresh: bool = False,
    cache_key: Any = _UNSET,
    soft_ttl_s: float = FS_ROLLUP_SOFT_TTL_S,
    hard_ttl_s: float | None = None,
    refresh_connect: Callable[[], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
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
    rollup_res = _get_fs_files_rollup_with_meta(
        con,
        refresh=refresh,
        cache_key=cache_key,
        soft_ttl_s=soft_ttl_s,
        hard_ttl_s=hard_ttl_s,
        refresh_connect=refresh_connect,
    )
    fr = rollup_res.rollup["stats"]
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
        "cached_at": rollup_res.cached_at,
        "stale": rollup_res.stale,
        "refreshing": rollup_res.refreshing,
        "refresh_error": rollup_res.refresh_error,
    }


def _catalog_children_map(loc_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """Map catalog Location IDs (e.g. `lrc://...`) to library Location IDs referencing them via `data.catalog_uri`."""
    by_uri = {
        str(uri).rstrip("/").casefold(): lid
        for lid, row in loc_by_id.items()
        if (uri := row.get("uri"))
    }
    linked: dict[str, list[str]] = defaultdict(list)
    for lid, row in loc_by_id.items():
        raw_d = row.get("data")
        if type(raw_d) is dict or isinstance(raw_d, Mapping):
            raw_cat = raw_d.get("catalog_uri")
            if raw_cat:
                cat_id = by_uri.get(str(raw_cat).rstrip("/").casefold())
                if cat_id and cat_id != lid and lid not in linked[cat_id]:
                    linked[cat_id].append(lid)
    return linked


def _build_location_children_map(
    loc_by_id: Mapping[str, Mapping[str, Any]],
    cat_children: Mapping[str, Sequence[str]] | None = None,
) -> dict[str | None, list[str]]:
    """Build parent -> child Location IDs adjacency map once per call (including catalog links)."""
    children_map: dict[str | None, list[str]] = defaultdict(list)
    for lid, row in loc_by_id.items():
        children_map[row.get("parent_id")].append(lid)
    resolved_cat = _catalog_children_map(loc_by_id) if cat_children is None else cat_children
    for cat_id, lib_ids in resolved_cat.items():
        bucket = children_map[cat_id]
        for lib_id in lib_ids:
            if lib_id not in bucket:
                bucket.append(lib_id)
    return children_map


def _descendant_location_ids(
    loc_by_id: Mapping[str, Mapping[str, Any]],
    root_id: str,
    *,
    children_map: Mapping[str | None, Sequence[str]] | None = None,
) -> set[str]:
    cmap = _build_location_children_map(loc_by_id) if children_map is None else children_map
    seen: set[str] = {root_id}
    stack = [root_id]
    while stack:
        cur = stack.pop()
        for child in cmap.get(cur, ()):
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


def _has_direct_children_ids(con: Any, loc_ids: Sequence[str]) -> set[str]:
    """Return the subset of Location UUIDs that have at least one direct visible child row in `ONLY fs.files`."""
    ids = sorted({str(lid) for lid in loc_ids if _is_uuid(lid)})
    if not ids:
        return set()
    rows = _exec_rows(
        con,
        f"""
        SELECT t.id::text AS loc_id
        FROM unnest(%s::uuid[]) AS t(id)
        WHERE EXISTS (
            SELECT 1
            FROM ONLY fs.files f
            WHERE f.parent_id = t.id
              AND {_visible_file_sql("f")}
              AND NOT coalesce((f.data->>'manual_ignore')::boolean, false)
            LIMIT 1
        )
        """,
        (ids,),
    )
    return {str(r["loc_id"]) for r in rows}


def _subtree_location_aggs_from_rollup(
    con: Any,
    loc_by_id: Mapping[str, Mapping[str, Any]],
    target_loc_ids: Sequence[str],
    synced_map: Mapping[str, Mapping[str, Any]],
    rollup: Mapping[str, Any],
    *,
    include_types: bool = False,
    children_map: Mapping[str | None, Sequence[str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute per-location subtree totals (and optional `type_counts`) from the cached `fs.files` rollup."""
    cmap = _build_location_children_map(loc_by_id) if children_map is None else children_map
    desc_memo: dict[str, set[str]] = {}

    def _desc(lid: str) -> set[str]:
        hit = desc_memo.get(lid)
        if hit is None:
            hit = _descendant_location_ids(loc_by_id, lid, children_map=cmap)
            desc_memo[lid] = hit
        return hit

    desc_by_target: dict[str, set[str]] = {
        tid: _desc(tid)
        for tid in target_loc_ids
        if tid in loc_by_id
    }
    if not desc_by_target:
        return {}

    by_uri: dict[str, str] = {
        str(r.get("uri") or "").rstrip("/").casefold(): lid
        for lid, r in loc_by_id.items()
        if r.get("uri")
    }
    loc_uris_sorted = sorted(by_uri.items(), key=lambda kv: len(kv[0]), reverse=True)

    per_loc: dict[str, dict[str, Any]] = {}
    for row in rollup.get("agg_rows") or ():
        lu = str(row.get("location_uri") or "").rstrip("/").casefold()
        rh = str(row.get("root_host") or "").rstrip("/").casefold()
        sh = str(row.get("s1_share") or "")
        lid: str | None = None
        if lu:
            lid = by_uri.get(lu)
            if lid is None:
                for cand_u, cand_id in loc_uris_sorted:
                    if lu.startswith(cand_u + "/"):
                        lid = cand_id
                        break
        if lid is None and sh:
            lid = by_uri.get(f"smb://s1.karel.in/{sh}".casefold())
        if lid is None and rh:
            lid = by_uri.get(rh)
        if lid is None:
            continue

        cur = per_loc.get(lid)
        if cur is None:
            cur = {
                "folders": 0,
                "files": 0,
                "bytes": 0,
                "sessions": 0,
                "span_start": None,
                "span_end": None,
                "type_counts": {},
            }
            per_loc[lid] = cur
        cur["folders"] += int(row.get("vis_folders") or 0)
        cur["files"] += int(row.get("vis_files") or 0)
        cur["bytes"] += int(row.get("vis_bytes") or 0)
        cur["sessions"] += int(row.get("vis_sessions") or 0)
        cur["span_start"] = _min_ts(cur["span_start"], row.get("first_modified"))
        cur["span_end"] = _max_ts(cur["span_end"], row.get("last_modified"))
        if include_types:
            tc = row.get("type_counts")
            if isinstance(tc, Mapping):
                dst_tc = cur["type_counts"]
                for k, v in tc.items():
                    cnt = int(v or 0)
                    if k and cnt > 0:
                        dst_tc[str(k)] = int(dst_tc.get(str(k), 0)) + cnt

    direct_check_ids: set[str] = set(desc_by_target.keys())
    for tid in desc_by_target:
        own_sync = synced_map.get(tid)
        own_sync_id = str(own_sync["id"]) if own_sync and own_sync.get("id") else None
        if own_sync_id and own_sync_id in loc_by_id:
            direct_check_ids.add(own_sync_id)
    has_direct_set = _has_direct_children_ids(con, sorted(direct_check_ids))

    rolled: dict[str, dict[str, Any]] = {}
    for tid, dset in desc_by_target.items():
        counted_ids: set[str] = set()
        for lid in dset:
            sinfo = synced_map.get(lid)
            sid = str(sinfo["id"]) if sinfo and sinfo.get("id") else None
            if sid and sid in loc_by_id:
                remote_desc = _desc(sid)
                r_files = sum(per_loc.get(rid, {}).get("files", 0) for rid in remote_desc)
                r_bytes = sum(per_loc.get(rid, {}).get("bytes", 0) for rid in remote_desc)
                r_folders = sum(per_loc.get(rid, {}).get("folders", 0) for rid in remote_desc)
                loc_own = per_loc.get(lid, {})
                l_files = int(loc_own.get("files", 0))
                l_bytes = int(loc_own.get("bytes", 0))
                l_folders = int(loc_own.get("folders", 0))
                if (r_files > 0 or r_folders > 0) and (r_files, r_bytes, r_folders) >= (l_files, l_bytes, l_folders):
                    counted_ids.update(remote_desc)
                    continue
            counted_ids.add(lid)
        parts = [per_loc[cid] for cid in counted_ids if cid in per_loc]
        own_sync = synced_map.get(tid)
        own_sync_id = str(own_sync["id"]) if own_sync and own_sync.get("id") else None
        span_start: Any = None
        span_end: Any = None
        for p in parts:
            span_start = _min_ts(span_start, p.get("span_start"))
            span_end = _max_ts(span_end, p.get("span_end"))
        entry_agg: dict[str, Any] = {
            "has_direct_children": bool(tid in has_direct_set or (own_sync_id and own_sync_id in has_direct_set)),
            "folders": sum(p["folders"] for p in parts),
            "files": sum(p["files"] for p in parts),
            "bytes": sum(p["bytes"] for p in parts),
            "sessions": sum(p["sessions"] for p in parts),
            "span_start": span_start,
            "span_end": span_end,
        }
        if include_types:
            merged_tc: dict[str, int] = {}
            for p in parts:
                for k, v in (p.get("type_counts") or {}).items():
                    merged_tc[k] = merged_tc.get(k, 0) + int(v or 0)
            entry_agg["type_counts"] = merged_tc
        rolled[tid] = entry_agg
    return rolled


def _subtree_location_aggs(
    con: Any,
    loc_by_id: Mapping[str, Mapping[str, Any]],
    target_loc_ids: Sequence[str],
    synced_by_from: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    include_types: bool = False,
    refresh_connect: Callable[[], AbstractContextManager[Any]] | None = None,
    children_map: Mapping[str | None, Sequence[str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Aggregate folders, files, bytes, sessions, span, and direct-child presence across each location's full subtree,
    following `synced_to` links to canonical remote targets without double-counting."""
    if not target_loc_ids:
        return {}
    synced_map = synced_by_from or {}
    cmap = _build_location_children_map(loc_by_id) if children_map is None else children_map
    if _pg_cache_key(con) is not None:
        rollup = _get_fs_files_rollup(con, refresh=False, refresh_connect=refresh_connect)
        if not rollup.get("enriched"):
            rollup = _get_fs_files_rollup(con, refresh=True, refresh_connect=refresh_connect)
        if rollup.get("enriched"):
            return _subtree_location_aggs_from_rollup(
                con,
                loc_by_id,
                target_loc_ids,
                synced_map,
                rollup,
                include_types=include_types,
                children_map=cmap,
            )
    desc_memo: dict[str, set[str]] = {}

    def _desc(lid: str) -> set[str]:
        hit = desc_memo.get(lid)
        if hit is None:
            hit = _descendant_location_ids(loc_by_id, lid, children_map=cmap)
            desc_memo[lid] = hit
        return hit

    desc_by_target: dict[str, set[str]] = {
        tid: _desc(tid)
        for tid in target_loc_ids
        if tid in loc_by_id
    }
    query_ids: set[str] = set()
    for dset in desc_by_target.values():
        query_ids.update(dset)
        for lid in dset:
            sinfo = synced_map.get(lid)
            sid = str(sinfo["id"]) if sinfo and sinfo.get("id") else None
            if sid and sid in loc_by_id:
                query_ids.update(_desc(sid))
    all_loc_ids = sorted(query_ids)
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
              AND NOT coalesce((f.data->>'manual_ignore')::boolean, false)
              AND """ + _visible_file_sql("f") + """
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
               min(lower(f.span)) FILTER (WHERE """ + _valid_span_sql("lower(f.span)", "f.type") + """) AS span_start,
               max(coalesce(upper(f.span), lower(f.span))) FILTER (WHERE """ + _valid_span_sql("coalesce(upper(f.span), lower(f.span))", "f.type") + """) AS span_end
        FROM folder_map fm
        JOIN ONLY fs.files f ON f.parent_id = fm.node_id
        WHERE """ + _visible_file_sql("f") + """
          AND NOT coalesce((f.data->>'manual_ignore')::boolean, false)
        GROUP BY fm.loc_id
        """,
        (
            all_loc_ids,
            OUT_OF_SIGHT_MASK,
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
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
        # For each descendant location with a `synced_to` target, pick whichever side (local vs remote)
        # holds the richer indexed dataset so local synced copies never show 0/Not indexed, richer local
        # indexes (like D:/Work) aren't shrunk down to sparser remotes, and neither side is double-counted.
        counted_ids: set[str] = set()
        for lid in dset:
            sinfo = synced_map.get(lid)
            sid = str(sinfo["id"]) if sinfo and sinfo.get("id") else None
            if sid and sid in loc_by_id:
                remote_desc = _desc(sid)
                r_files = sum(per_loc.get(rid, {}).get("files", 0) for rid in remote_desc)
                r_bytes = sum(per_loc.get(rid, {}).get("bytes", 0) for rid in remote_desc)
                r_folders = sum(per_loc.get(rid, {}).get("folders", 0) for rid in remote_desc)
                loc_own = per_loc.get(lid, {})
                l_files = int(loc_own.get("files", 0))
                l_bytes = int(loc_own.get("bytes", 0))
                l_folders = int(loc_own.get("folders", 0))
                if (r_files > 0 or r_folders > 0) and (r_files, r_bytes, r_folders) >= (l_files, l_bytes, l_folders):
                    counted_ids.update(remote_desc)
                    continue
            counted_ids.add(lid)
        parts = [per_loc[cid] for cid in counted_ids if cid in per_loc]
        own = per_loc.get(tid)
        own_sync = synced_map.get(tid)
        own_sync_id = str(own_sync["id"]) if own_sync and own_sync.get("id") else None
        own_remote = per_loc.get(own_sync_id) if own_sync_id else None
        starts = [p["span_start"] for p in parts if p.get("span_start") is not None]
        ends = [p["span_end"] for p in parts if p.get("span_end") is not None]
        rolled[tid] = {
            "has_direct_children": bool(
                (own and own["direct_count"] > 0) or (own_remote and own_remote["direct_count"] > 0)
            ),
            "folders": sum(p["folders"] for p in parts),
            "files": sum(p["files"] for p in parts),
            "bytes": sum(p["bytes"] for p in parts),
            "sessions": sum(p["sessions"] for p in parts),
            "span_start": min(starts) if starts else None,
            "span_end": max(ends) if ends else None,
        }
    return rolled


def _subtree_folder_aggs(con: Any, folder_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Aggregate recursive subtree folders, files, bytes, sized_files, sessions, and valid spans for folders."""
    if not folder_ids:
        return {}
    rows = _exec_rows(
        con,
        """
        WITH RECURSIVE folder_map AS (
            SELECT id AS node_id, id AS root_id, 0 AS depth
            FROM ONLY fs.files
            WHERE id = ANY(%s::uuid[])
              AND """ + _visible_file_sql() + """
              AND NOT coalesce((data->>'manual_ignore')::boolean, false)
            UNION ALL
            SELECT f.id AS node_id, fm.root_id, fm.depth + 1
            FROM ONLY fs.files f
            JOIN folder_map fm ON f.parent_id = fm.node_id
            WHERE fm.depth < 32
              AND (f.type = ANY(%s::text[]) OR coalesce((f.data->>'is_folder')::boolean, false))
              AND NOT coalesce((f.data->>'manual_ignore')::boolean, false)
              AND """ + _visible_file_sql("f") + """
        )
        SELECT fm.root_id::text AS parent_id,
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
               count(*) FILTER (
                   WHERE NOT (f.type = ANY(%s::text[]) OR coalesce((f.data->>'is_folder')::boolean, false))
                     AND (f.data->>'size') ~ '^[0-9]+$'
               )::int AS sized_files,
               count(*) FILTER (WHERE f.type = 'session')::int AS sessions,
               min(lower(f.span)) FILTER (WHERE """ + _valid_span_sql("lower(f.span)", "f.type") + """) AS span_start,
               max(coalesce(upper(f.span), lower(f.span))) FILTER (WHERE """ + _valid_span_sql("coalesce(upper(f.span), lower(f.span))", "f.type") + """) AS span_end
        FROM folder_map fm
        JOIN ONLY fs.files f ON f.parent_id = fm.node_id
        WHERE """ + _visible_file_sql("f") + """
          AND NOT coalesce((f.data->>'manual_ignore')::boolean, false)
        GROUP BY fm.root_id
        """,
        (
            list(folder_ids),
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
            list(FOLDER_TYPES),
        ),
    )
    return {
        str(r["parent_id"]): {
            "folders": int(r["folders"] or 0),
            "files": int(r["files"] or 0),
            "bytes": int(r["bytes"] or 0),
            "sized_files": int(r["sized_files"] or 0),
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
    synced: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    lid = str(row["id"])
    canonical = str(row.get("uri") or "")
    parsed = urlsplit(canonical)
    is_local = parsed.scheme == "file" and (not parsed.netloc or parsed.netloc.casefold() == host_name)
    data = row.get("data") if isinstance(row.get("data"), Mapping) else {}
    file_count = int((agg or {}).get("files") or data.get("files") or 0)
    folder_count = int((agg or {}).get("folders") or data.get("folders") or 0)
    total_size = int((agg or {}).get("bytes") or data.get("bytes") or data.get("quota_used") or 0)
    special_kind = _special_kind_for(row, synced)
    has_direct = False if special_kind == "host" else (
        bool((agg or {}).get("has_direct_children")) if agg and "has_direct_children" in agg else bool(
            agg and (agg.get("files", 0) > 0 or agg.get("folders", 0) > 0)
        )
    )
    is_indexed = bool(has_direct or file_count > 0 or folder_count > 0)
    sync_payload: dict[str, Any] | None = dict(synced) if synced else None
    if sync_payload is None and special_kind == "google_drive":
        sync_payload = {
            "id": None,
            "uri": None,
            "title": "Google Drive",
            "kind": "google_drive",
            "provider": "Google Drive",
        }
    elif sync_payload is None and special_kind == "dropbox":
        sync_payload = {
            "id": None,
            "uri": None,
            "title": "Dropbox",
            "kind": "dropbox",
            "provider": "Dropbox",
        }
    sync_provider = str(sync_payload["provider"]) if sync_payload and sync_payload.get("provider") else None
    span_obj = _serialize_span((agg or {}).get("span_start"), (agg or {}).get("span_end"), is_photo=True)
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
            "span": span_obj,
            "metadata": {"type": special_kind},
        }
        if has_direct
        else None
    )
    entry: dict[str, Any] = {
        "id": lid,
        "uid": lid,
        "type": "location",
        "location_kind": str(row.get("kind") or ""),
        "location_category": location_category(row),
        "special_kind": special_kind,
        "manual_ignore": bool(data.get("manual_ignore")),
        "is_cloud_synced": bool(sync_provider and sync_provider.casefold() != "obsidian"),
        "sync_provider": sync_provider,
        "synced_to": sync_payload,
        "synced_to_id": sync_payload["id"] if sync_payload else None,
        "synced_to_uri": sync_payload["uri"] if sync_payload else None,
        "name": str(row.get("title") or lid),
        "uri": canonical,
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
        "span": span_obj,
        "summary": {
            "location_id": lid,
            "file_count": file_count,
            "total_size": total_size,
            "is_indexed": is_indexed,
            "is_processing": False,
        },
        "root_folder": root_folder,
    }
    loc_hints = resolve_location_display(
        {
            **row,
            **entry,
            "type": str(row.get("type") or entry["type"]),
            "title": str(row.get("title") or entry["name"]),
            "uri": canonical,
        }
    )
    apply_display_hints(entry, loc_hints, overwrite_display_name=True, overwrite_subtitle=True)
    if root_folder is not None:
        apply_display_hints(root_folder, loc_hints, overwrite_display_name=True, overwrite_subtitle=True)
    return entry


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
    rkind = str(row.get("kind") or "").strip()
    display_type = "video" if (rtype == "photo" and rkind.casefold() == "lrc_video") else rtype
    is_folder = rtype in FOLDER_TYPES or bool(data.get("is_folder"))
    uri = str(row.get("uri") or meta.get("uri") or "")
    uri_name = PurePosixPath(unquote(urlsplit(uri).path)).name if uri else ""
    raw_title = str(row.get("title") or "").strip()
    is_photo = rtype == "photo"
    gppu_meta: dict[str, Any] = {"type": display_type}
    if not is_folder and rtype == "session" and uri_name:
        name = uri_name
        if raw_title and raw_title != uri_name:
            gppu_meta["session_title"] = raw_title
    elif is_folder and uri_name:
        name = uri_name
        if raw_title and raw_title.casefold() != uri_name.casefold():
            gppu_meta["display_title"] = raw_title
    else:
        name = raw_title or uri_name or fid
    if meta.get("slug"):
        gppu_meta["named_folder_slug"] = str(meta["slug"])
    row_span = _serialize_span(row.get("span_start"), row.get("span_end"), is_photo=is_photo)
    agg_span = (
        _serialize_span(child_agg.get("span_start"), child_agg.get("span_end"), is_photo=True)
        if child_agg
        else None
    )
    eff_span = agg_span or row_span
    span_pair = [eff_span["lower"], eff_span["upper"]] if eff_span and eff_span.get("lower") and eff_span.get("upper") else None
    if rkind:
        gppu_meta["kind"] = rkind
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
        "is_repo",
        "repo",
        "doc_title",
        "frontmatter_error",
        "tags",
    ):
        if extra_key in data and data[extra_key] is not None:
            gppu_meta[extra_key] = data[extra_key]
    fm = meta.get("frontmatter")
    if isinstance(fm, Mapping) and fm:
        gppu_meta["frontmatter"] = dict(fm)
    meta_tags = meta.get("tags")
    if isinstance(meta_tags, list) and meta_tags:
        gppu_meta["tags"] = [str(t) for t in meta_tags if t is not None]
    if isinstance(meta.get("obsidian"), Mapping):
        gppu_meta["obsidian"] = dict(meta["obsidian"])

    if is_folder:
        manual_ignored = bool(data.get("manual_ignore")) or bool(data.get("ignored"))
        auto_ignored = is_ignored_folder(name)
        if manual_ignored or auto_ignored:
            gppu_meta["type"] = "ignored"
            if manual_ignored:
                gppu_meta["manual_ignore"] = True
            entry: dict[str, Any] = {
                "id": fid,
                "uid": fid,
                "type": "folder",
                "name": name,
                "uri": uri,
                "path": str(data.get("rel_path") or ""),
                "inside": str(data.get("rel_path") or ""),
                "container": "",
                "file_location_id": location_id,
                "folder_class_id": "Ignored",
                "child_folder_count": None,
                "child_file_count": None,
                "total_size": None,
                "span": row_span,
                "processing": False,
                "metadata": gppu_meta,
            }
            apply_display_hints(
                entry,
                resolve_file_display(
                    {
                        **entry,
                        "type": rtype if rtype in FOLDER_TYPES else "folder",
                        "kind": rkind,
                        "status": row.get("status") or "ignored",
                        "is_folder": True,
                        "data": data,
                        "meta": meta,
                    }
                ),
                overwrite_display_name=False,
                overwrite_subtitle=True,
            )
            return entry
        has_counts = child_agg is not None
        file_count = int(child_agg["files"]) if has_counts else 0
        folder_count = int(child_agg["folders"]) if has_counts else 0
        bytes_val = int(child_agg["bytes"]) if has_counts else 0
        sized_files = int(child_agg.get("sized_files", file_count)) if has_counts else 0
        total_size: int | None = (
            None if (file_count > 0 and bytes_val == 0 and sized_files == 0) else bytes_val
        )
        entry = {
            "id": fid,
            "uid": fid,
            "type": "folder",
            "name": name,
            "uri": uri,
            "path": str(data.get("rel_path") or ""),
            "inside": str(data.get("rel_path") or ""),
            "container": "",
            "file_location_id": location_id,
            "folder_class_id": None,
            "child_folder_count": folder_count,
            "child_file_count": file_count,
            "total_size": total_size,
            "span": eff_span,
            "processing": False,
            "metadata": gppu_meta,
        }
        apply_display_hints(
            entry,
            resolve_file_display(
                {
                    **entry,
                    "type": rtype if rtype in FOLDER_TYPES else "folder",
                    "kind": rkind,
                    "status": row.get("status") or "active",
                    "is_folder": True,
                    "data": data,
                    "meta": meta,
                }
            ),
            overwrite_display_name=False,
            overwrite_subtitle=True,
        )
        return entry

    ext = PurePosixPath(name).suffix.lstrip(".")
    stem = PurePosixPath(name).stem if ext else name
    raw_size = data.get("size")
    size_int = int(raw_size) if isinstance(raw_size, int) or (isinstance(raw_size, str) and raw_size.isdigit()) else 0
    entry = {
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
        "modified_at": _iso_or_none(data.get("modified_at") or (row_span["upper"] if row_span else None) or row.get("updated")),
        "span": row_span,
        "metadata": gppu_meta,
    }
    apply_display_hints(
        entry,
        resolve_file_display(
            {
                **entry,
                "type": display_type,
                "kind": rkind,
                "status": row.get("status") or "active",
                "is_folder": False,
                "is_archive": bool(data.get("is_archive") or rtype == "archive"),
                "data": data,
                "meta": meta,
            }
        ),
        overwrite_display_name=False,
        overwrite_subtitle=True,
    )
    return entry


def _resolve_folder_row(con: Any, folder_id: str) -> dict[str, Any]:
    needle = str(folder_id or "").strip()
    if not needle:
        raise ValueError("folder_id must be non-empty")
    if _is_uuid(needle):
        row = _exec_one(
            con,
            f"""
            SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                   meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                   data, meta, updated
            FROM ONLY fs.files
            WHERE id = %s::uuid
              AND {_visible_file_sql()}
            """,
            (needle,),
        )
    else:
        row = _exec_one(
            con,
            f"""
            SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                   meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                   data, meta, updated
            FROM ONLY fs.files
            WHERE meta->>'uri' = %s
              AND {_visible_file_sql()}
            LIMIT 1
            """,
            (needle,),
        )
    if row is None:
        raise LookupError(f"folder {needle!r} not found in d26.fs.files")
    return row


def _virtual_folder_entry(
    *,
    uri: str,
    name: str,
    inside: str,
    location_id: str,
    agg: Mapping[str, Any],
) -> dict[str, Any]:
    """Synthesize a folder entry for an intermediate directory implied by flat-ingested URI descendants."""
    files = int(agg.get("files") or 0)
    folders = int(agg.get("folders") or 0)
    bytes_val = int(agg.get("bytes") or 0)
    sized_files = int(agg.get("sized_files", files))
    total_size: int | None = None if (files > 0 and bytes_val == 0 and sized_files == 0) else bytes_val
    span_obj = _serialize_span(agg.get("span_start"), agg.get("span_end"), is_photo=True)
    span_pair = (
        [span_obj["lower"], span_obj["upper"]]
        if span_obj and span_obj.get("lower") and span_obj.get("upper")
        else None
    )
    meta: dict[str, Any] = {"type": "folder"}
    if span_pair:
        meta["span"] = span_pair
    entry: dict[str, Any] = {
        "id": uri,
        "uid": uri,
        "type": "folder",
        "name": name,
        "uri": uri,
        "path": inside,
        "inside": inside,
        "container": "",
        "file_location_id": location_id,
        "folder_class_id": None,
        "child_folder_count": folders,
        "child_file_count": files,
        "total_size": total_size,
        "span": span_obj,
        "processing": False,
        "metadata": meta,
    }
    apply_display_hints(
        entry,
        resolve_file_display({**entry, "is_folder": True}),
        overwrite_display_name=False,
        overwrite_subtitle=True,
    )
    return entry


def _merge_flat_agg_into_folder(entry: dict[str, Any], flat_agg: Mapping[str, Any]) -> None:
    """Merge disjoint flat-ingested descendant counts, bytes, and span into an existing folder entry."""
    flat_files = int(flat_agg.get("files") or 0)
    flat_bytes = int(flat_agg.get("bytes") or 0)
    flat_sized = int(flat_agg.get("sized_files", flat_files))
    entry["child_file_count"] = int(entry.get("child_file_count") or 0) + flat_files
    if flat_bytes > 0 or (flat_sized > 0 and entry.get("total_size") is None):
        entry["total_size"] = int(entry.get("total_size") or 0) + flat_bytes
    flat_span = _serialize_span(flat_agg.get("span_start"), flat_agg.get("span_end"), is_photo=True)
    if flat_span:
        cur = entry.get("span") if isinstance(entry.get("span"), Mapping) else None
        lo_vals = [v for v in (cur.get("lower") if cur else None, flat_span.get("lower")) if v]
        hi_vals = [v for v in (cur.get("upper") if cur else None, flat_span.get("upper")) if v]
        merged_lo = min(lo_vals) if lo_vals else None
        merged_hi = max(hi_vals) if hi_vals else None
        if merged_lo or merged_hi:
            entry["span"] = {"lower": merged_lo or merged_hi, "upper": merged_hi or merged_lo}
            meta = dict(entry.get("metadata") or {})
            meta["span"] = [entry["span"]["lower"], entry["span"]["upper"]]
            entry["metadata"] = meta


def _find_owner_location_for_uri(
    locs: Sequence[Mapping[str, Any]],
    synced_map: Mapping[str, Mapping[str, Any]],
    target_uri: str,
) -> tuple[str, str] | None:
    """Find the deepest Location whose URI (or `synced_to` URI) is a strict prefix of `target_uri`."""
    norm_target = target_uri.rstrip("/")
    low_target = norm_target.casefold()
    best: tuple[int, str, str] | None = None
    for loc in locs:
        lid = str(loc["id"])
        candidates = [str(loc.get("uri") or "").rstrip("/")]
        sinfo = synced_map.get(lid)
        if sinfo and sinfo.get("uri"):
            candidates.append(str(sinfo["uri"]).rstrip("/"))
        for cand in candidates:
            if not cand:
                continue
            low_cand = cand.casefold()
            if low_target.startswith(low_cand + "/") and (best is None or len(cand) > best[0]):
                best = (len(cand), lid, cand)
    if best is None:
        return None
    return best[1], best[2]


def _flat_rollup_query(
    con: Any,
    parent_prefixes: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Aggregate flat-ingested nested rows (`'/' in rel`) grouped by first path segment under `(parent_id, prefix)` pairs."""
    if not parent_prefixes:
        return []
    values_sql = ", ".join("(%s::uuid, %s::text)" for _ in parent_prefixes)
    params: list[Any] = []
    for pid, pref in parent_prefixes:
        params.extend((pid, pref.rstrip("/")))
    params.extend((
        list(FOLDER_TYPES),
        list(FOLDER_TYPES),
        list(FOLDER_TYPES),
        list(FOLDER_TYPES),
    ))
    return _exec_rows(
        con,
        f"""
        WITH bases(pid, prefix) AS (VALUES {values_sql}),
        rel_rows AS (
            SELECT f.type, f.data, lower(f.span) AS span_start, upper(f.span) AS span_end,
                   substring(f.meta->>'uri' FROM length(b.prefix) + 2) AS rel
            FROM ONLY fs.files f
            JOIN bases b ON f.parent_id = b.pid
            WHERE {_visible_file_sql("f")}
              AND f.meta->>'uri' IS NOT NULL
              AND left(lower(f.meta->>'uri'), length(b.prefix) + 1) = lower(b.prefix) || '/'
        )
        SELECT split_part(rel, '/', 1) AS seg,
               count(DISTINCT CASE
                   WHEN position('/' IN substring(rel FROM position('/' IN rel) + 1)) > 0
                   THEN split_part(rel, '/', 2)
               END)::int
               + count(*) FILTER (
                   WHERE position('/' IN substring(rel FROM position('/' IN rel) + 1)) = 0
                     AND (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))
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
               count(*) FILTER (
                   WHERE NOT (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))
                     AND (data->>'size') ~ '^[0-9]+$'
               )::int AS sized_files,
               min(span_start) FILTER (WHERE {_valid_span_sql("span_start", "type")}) AS span_start,
               max(coalesce(span_end, span_start)) FILTER (WHERE {_valid_span_sql("coalesce(span_end, span_start)", "type")}) AS span_end
        FROM rel_rows
        WHERE position('/' IN rel) > 0
        GROUP BY split_part(rel, '/', 1)
        ORDER BY seg ASC
        """,
        params,
    )


def _flat_direct_files_query(
    con: Any,
    parent_prefixes: Sequence[tuple[str, str]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Return flat-ingested direct leaf rows (`'/' not in rel`) immediately under `(parent_id, prefix)` pairs."""
    if not parent_prefixes:
        return []
    values_sql = ", ".join("(%s::uuid, %s::text)" for _ in parent_prefixes)
    params: list[Any] = []
    for pid, pref in parent_prefixes:
        params.extend((pid, pref.rstrip("/")))
    params.extend((list(FOLDER_TYPES), max(1, min(2000, int(limit)))))
    return _exec_rows(
        con,
        f"""
        WITH bases(pid, prefix) AS (VALUES {values_sql}),
        rel_rows AS (
            SELECT f.id::text AS id, f.parent_id::text AS parent_id, f.type, f.kind, f.title,
                   f.meta->>'uri' AS uri, lower(f.span) AS span_start, upper(f.span) AS span_end,
                   f.data, f.meta, f.updated,
                   substring(f.meta->>'uri' FROM length(b.prefix) + 2) AS rel
            FROM ONLY fs.files f
            JOIN bases b ON f.parent_id = b.pid
            WHERE {_visible_file_sql("f")}
              AND f.meta->>'uri' IS NOT NULL
              AND left(lower(f.meta->>'uri'), length(b.prefix) + 1) = lower(b.prefix) || '/'
        )
        SELECT id, parent_id, type, kind, title, uri, span_start, span_end, data, meta, updated
        FROM rel_rows
        WHERE rel <> '' AND position('/' IN rel) = 0
        ORDER BY (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false)) DESC,
                 rel ASC, id ASC
        LIMIT %s
        """,
        params,
    )


def _flat_prefix_summary(
    con: Any,
    parent_prefixes: Sequence[tuple[str, str]],
) -> dict[str, Any] | None:
    """Aggregate total files, subfolders, bytes, and valid span across all flat rows under `(parent_id, prefix)`."""
    if not parent_prefixes:
        return None
    values_sql = ", ".join("(%s::uuid, %s::text)" for _ in parent_prefixes)
    params: list[Any] = []
    for pid, pref in parent_prefixes:
        params.extend((pid, pref.rstrip("/")))
    params.extend((
        list(FOLDER_TYPES),
        list(FOLDER_TYPES),
        list(FOLDER_TYPES),
        list(FOLDER_TYPES),
    ))
    row = _exec_one(
        con,
        f"""
        WITH bases(pid, prefix) AS (VALUES {values_sql}),
        rel_rows AS (
            SELECT f.type, f.data, lower(f.span) AS span_start, upper(f.span) AS span_end,
                   substring(f.meta->>'uri' FROM length(b.prefix) + 2) AS rel
            FROM ONLY fs.files f
            JOIN bases b ON f.parent_id = b.pid
            WHERE {_visible_file_sql("f")}
              AND f.meta->>'uri' IS NOT NULL
              AND left(lower(f.meta->>'uri'), length(b.prefix) + 1) = lower(b.prefix) || '/'
        )
        SELECT count(*)::int AS total_rows,
               count(DISTINCT CASE WHEN position('/' IN rel) > 0 THEN split_part(rel, '/', 1) END)::int
               + count(*) FILTER (
                   WHERE position('/' IN rel) = 0
                     AND (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))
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
               count(*) FILTER (
                   WHERE NOT (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))
                     AND (data->>'size') ~ '^[0-9]+$'
               )::int AS sized_files,
               min(span_start) FILTER (WHERE {_valid_span_sql("span_start", "type")}) AS span_start,
               max(coalesce(span_end, span_start)) FILTER (WHERE {_valid_span_sql("coalesce(span_end, span_start)", "type")}) AS span_end
        FROM rel_rows
        """,
        params,
    )
    if not row or int(row.get("total_rows") or 0) == 0:
        return None
    return {
        "folders": int(row.get("folders") or 0),
        "files": int(row.get("files") or 0),
        "bytes": int(row.get("bytes") or 0),
        "sized_files": int(row.get("sized_files") or 0),
        "span_start": row.get("span_start"),
        "span_end": row.get("span_end"),
    }


def _flat_parent_prefixes_for_folder(
    loc_by_id: Mapping[str, Mapping[str, Any]],
    synced_map: Mapping[str, Mapping[str, Any]],
    owner_loc_id: str,
    folder_uri: str,
) -> list[tuple[str, str]]:
    """Build `(parent_location_id, folder_prefix)` pairs across a location and its synced counterpart(s)."""
    clean_uri = folder_uri.rstrip("/")
    if not clean_uri or not owner_loc_id:
        return []
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(pid: str, pref: str) -> None:
        key = (pid, pref.rstrip("/"))
        if pid and pref and key not in seen:
            seen.add(key)
            pairs.append(key)

    _add(owner_loc_id, clean_uri)
    owner_row = loc_by_id.get(owner_loc_id)
    owner_uri = str(owner_row.get("uri") or "").rstrip("/") if owner_row else ""
    rel: str | None = None
    if owner_uri and clean_uri.casefold().startswith(owner_uri.casefold() + "/"):
        rel = clean_uri[len(owner_uri) + 1:]

    # Forward synced_to (local -> remote)
    sinfo = synced_map.get(owner_loc_id)
    if sinfo and sinfo.get("id") and sinfo["id"] in loc_by_id:
        sid = str(sinfo["id"])
        s_uri = str(sinfo.get("uri") or loc_by_id[sid].get("uri") or "").rstrip("/")
        if rel is not None and s_uri:
            _add(sid, f"{s_uri}/{rel}")
        else:
            _add(sid, clean_uri)

    # Reverse synced_to (remote -> local, e.g., Projects folder came from s1 while flat sessions live under D:/Projects)
    for from_id, info in synced_map.items():
        if str(info.get("id") or "") == owner_loc_id and from_id in loc_by_id:
            from_uri = str(loc_by_id[from_id].get("uri") or "").rstrip("/")
            if rel is not None and from_uri:
                _add(from_id, f"{from_uri}/{rel}")
            else:
                _add(from_id, clean_uri)
    return pairs


def fileindexer_children(
    con: Any,
    *,
    location: str = "",
    folder: str = "",
    view: str = "host",
    host: str | None = None,
    limit: int = 500,
    refresh_connect: Callable[[], AbstractContextManager[Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return direct children under the root (`view='host'|'catalog'`), a Location, or a Folder in `d26.fs.*`."""
    host_name = _local_host(host)
    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    synced_map = _load_synced_links(con)
    children_of: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for r in locs:
        children_of[r.get("parent_id")].append(r)

    if folder:
        norm_folder = str(folder).strip().rstrip("/")
        # If `folder` points directly at a Location URI (e.g., expanding E:/Photos -> Photos), delegate cleanly.
        if not _is_uuid(norm_folder) and "://" in norm_folder:
            low_f = norm_folder.casefold()
            matched_loc = next(
                (str(r["id"]) for r in locs if str(r.get("uri") or "").rstrip("/").casefold() == low_f),
                None,
            )
            if matched_loc is not None:
                return fileindexer_children(
                    con,
                    location=matched_loc,
                    view=view,
                    host=host,
                    limit=limit,
                    refresh_connect=refresh_connect,
                )

        try:
            frow = _resolve_folder_row(con, folder)
        except LookupError:
            if "://" not in norm_folder:
                raise
            owner_match = _find_owner_location_for_uri(locs, synced_map, norm_folder)
            if owner_match is None:
                raise
            owner_loc_id, owner_prefix = owner_match
            parent_prefixes = _flat_parent_prefixes_for_folder(loc_by_id, synced_map, owner_loc_id, norm_folder)
            rollups = _flat_rollup_query(con, parent_prefixes)
            leaf_rows = _flat_direct_files_query(con, parent_prefixes, limit=limit)
            rel_base = norm_folder[len(owner_prefix) + 1:] if norm_folder.casefold().startswith(owner_prefix.casefold() + "/") else ""
            entries: list[dict[str, Any]] = []
            for rr in rollups:
                seg = str(rr["seg"])
                child_uri = f"{norm_folder}/{seg}"
                child_inside = f"{rel_base}/{seg}" if rel_base else seg
                entries.append(_virtual_folder_entry(uri=child_uri, name=seg, inside=child_inside, location_id=owner_loc_id, agg=rr))
            seen_leaf: set[str] = set()
            for lr in leaf_rows:
                l_uri = str(lr.get("uri") or "").rstrip("/").casefold()
                if l_uri and l_uri in seen_leaf:
                    continue
                if l_uri:
                    seen_leaf.add(l_uri)
                entries.append(_file_row_to_entry(lr, location_id=owner_loc_id))
            return entries

        fid = str(frow["id"])
        owner_loc = _owner_location_id(con, loc_by_id, frow.get("parent_id"))
        frow_uri = str(frow.get("uri") or "").rstrip("/")

        if frow_uri:
            frows = _exec_rows(
                con,
                f"""
                SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                       meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                       data, meta, updated
                FROM ONLY fs.files
                WHERE parent_id = %s::uuid
                  AND {_visible_file_sql()}
                  AND (
                      meta->>'uri' IS NULL
                      OR left(lower(meta->>'uri'), length(%s) + 1) <> lower(%s) || '/'
                      OR position('/' IN substring(meta->>'uri' FROM length(%s) + 2)) = 0
                  )
                ORDER BY (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false)) DESC,
                         title ASC, id ASC
                LIMIT %s
                """,
                (fid, frow_uri, frow_uri, frow_uri, list(FOLDER_TYPES), max(1, min(2000, int(limit)))),
            )
        else:
            frows = _exec_rows(
                con,
                f"""
                SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                       meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                       data, meta, updated
                FROM ONLY fs.files
                WHERE parent_id = %s::uuid
                  AND {_visible_file_sql()}
                ORDER BY (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false)) DESC,
                         title ASC, id ASC
                LIMIT %s
                """,
                (fid, list(FOLDER_TYPES), max(1, min(2000, int(limit)))),
            )
        sub_folder_ids = [
            str(r["id"])
            for r in frows
            if str(r.get("type") or "") in FOLDER_TYPES or bool((r.get("data") or {}).get("is_folder"))
        ]
        aggs = _subtree_folder_aggs(con, sub_folder_ids)
        entries = [
            _file_row_to_entry(r, location_id=owner_loc or fid, child_agg=aggs.get(str(r["id"])))
            for r in frows
        ]
        # Merge any flat-ingested rows under this folder's URI prefix (e.g., sessions under D:/Work/09 or D:/Projects/10)
        if frow_uri and owner_loc:
            parent_prefixes = _flat_parent_prefixes_for_folder(loc_by_id, synced_map, owner_loc, frow_uri)
            rollups = _flat_rollup_query(con, parent_prefixes)
            leaf_rows = _flat_direct_files_query(con, parent_prefixes, limit=limit)
            existing_folders: dict[str, dict[str, Any]] = {}
            for e in entries:
                if e["type"] != "folder":
                    continue
                existing_folders[str(e["name"]).casefold()] = e
                e_tail = PurePosixPath(unquote(urlsplit(str(e.get("uri") or "")).path)).name
                if e_tail:
                    existing_folders[e_tail.casefold()] = e
            existing_files = {
                str(e["name"]).casefold() for e in entries if e["type"] == "file"
            }
            rel_base = str(frow.get("data", {}).get("rel_path") or "")
            for rr in rollups:
                seg = str(rr["seg"])
                ex = existing_folders.get(seg.casefold())
                if ex is not None:
                    _merge_flat_agg_into_folder(ex, rr)
                else:
                    child_uri = f"{frow_uri}/{seg}"
                    child_inside = f"{rel_base}/{seg}" if rel_base else seg
                    vf = _virtual_folder_entry(uri=child_uri, name=seg, inside=child_inside, location_id=owner_loc, agg=rr)
                    entries.append(vf)
                    existing_folders[seg.casefold()] = vf
            for lr in leaf_rows:
                fe = _file_row_to_entry(lr, location_id=owner_loc)
                if str(fe["name"]).casefold() not in existing_files:
                    entries.append(fe)
                    existing_files.add(str(fe["name"]).casefold())
        return entries

    cat_children = _catalog_children_map(loc_by_id)
    desc_cmap = _build_location_children_map(loc_by_id, cat_children=cat_children)

    if location and location in CATALOG_GROUP_BY_ID:
        cat_key, _group_label = CATALOG_GROUP_BY_ID[location]
        tops = children_of.get(None, [])
        members = [r for r in tops if location_category(r) == cat_key]
        mem_aggs = _subtree_location_aggs(
            con,
            loc_by_id,
            [str(r["id"]) for r in members],
            synced_map,
            refresh_connect=refresh_connect,
            children_map=desc_cmap,
        )
        return [
            _location_entry_dict(
                r,
                has_children=bool(children_of.get(str(r["id"])) or cat_children.get(str(r["id"]))),
                agg=mem_aggs.get(str(r["id"])),
                host_name=host_name,
                synced=synced_map.get(str(r["id"])),
            )
            for r in members
        ]

    if location:
        loc_id = _resolve_location_id(loc_by_id, location)
        loc_row = loc_by_id[loc_id]
        loc_uri = str(loc_row.get("uri") or "").rstrip("/")
        child_locs = list(children_of.get(loc_id, []))
        seen_child_ids = {str(r["id"]) for r in child_locs}
        for cid in cat_children.get(loc_id, ()):
            if cid not in seen_child_ids and cid in loc_by_id:
                child_locs.append(loc_by_id[cid])
                seen_child_ids.add(cid)
        loc_aggs = _subtree_location_aggs(
            con,
            loc_by_id,
            [str(r["id"]) for r in child_locs],
            synced_map,
            refresh_connect=refresh_connect,
            children_map=desc_cmap,
        )
        entries = [
            _location_entry_dict(
                r,
                has_children=bool(children_of.get(str(r["id"])) or cat_children.get(str(r["id"]))),
                agg=loc_aggs.get(str(r["id"])),
                host_name=host_name,
                synced=synced_map.get(str(r["id"])),
            )
            for r in child_locs
        ]
        loc_uris = {str(r.get("uri") or "").rstrip("/").casefold() for r in locs if r.get("uri")}
        child_loc_names = {
            unquote(urlsplit(str(r.get("uri") or "")).path).rstrip("/").rsplit("/", 1)[-1].casefold()
            for r in child_locs
            if r.get("uri")
        }
        sync_target = synced_map.get(loc_id)
        sync_target_id = str(sync_target["id"]) if sync_target and sync_target.get("id") in loc_by_id else None
        sync_target_uri = (
            str(sync_target.get("uri") or loc_by_id[sync_target_id].get("uri") or "").rstrip("/")
            if sync_target_id
            else ""
        )
        parent_prefixes: list[tuple[str, str]] = [(loc_id, loc_uri)]
        if sync_target_id and sync_target_id != loc_id:
            parent_prefixes.append((sync_target_id, sync_target_uri))

        values_sql = ", ".join("(%s::uuid, %s::text)" for _ in parent_prefixes)
        direct_params: list[Any] = []
        for pid, pref in parent_prefixes:
            direct_params.extend((pid, pref))
        direct_params.extend((loc_id, list(FOLDER_TYPES), max(1, min(2000, int(limit)))))

        frows = _exec_rows(
            con,
            f"""
            WITH bases(pid, prefix) AS (VALUES {values_sql}),
            rel_rows AS (
                SELECT f.id::text AS id, f.parent_id::text AS parent_id, f.type, f.kind, f.title,
                       f.meta->>'uri' AS uri, lower(f.span) AS span_start, upper(f.span) AS span_end,
                       f.data, f.meta, f.updated,
                       CASE
                           WHEN b.prefix <> '' AND f.meta->>'uri' IS NOT NULL
                            AND left(lower(f.meta->>'uri'), length(b.prefix) + 1) = lower(b.prefix) || '/'
                           THEN substring(f.meta->>'uri' FROM length(b.prefix) + 2)
                           ELSE NULL
                       END AS rel
                FROM ONLY fs.files f
                JOIN bases b ON f.parent_id = b.pid
                WHERE {_visible_file_sql("f")}
            )
            SELECT id, parent_id, type, kind, title, uri, span_start, span_end, data, meta, updated
            FROM rel_rows
            WHERE rel IS NULL OR position('/' IN rel) = 0
            ORDER BY (parent_id = %s) DESC,
                     (type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false)) DESC,
                     title ASC, id ASC
            LIMIT %s
            """,
            direct_params,
        )

        # Compute recursive subtree aggregates for ALL candidate direct folders BEFORE deduplicating
        # local vs synced rows so the richer folder subtree always wins (e.g., D:/Work vs sparse s1).
        candidate_folder_ids = [
            str(r["id"])
            for r in frows
            if str(r.get("type") or "") in FOLDER_TYPES or bool((r.get("data") or {}).get("is_folder"))
        ]
        sub_aggs = _subtree_folder_aggs(con, candidate_folder_ids)

        def _row_rank(r: Mapping[str, Any]) -> tuple[int, int, int, int]:
            agg = sub_aggs.get(str(r["id"])) or {}
            return (
                int(agg.get("files") or 0),
                int(agg.get("bytes") or 0),
                int(agg.get("folders") or 0),
                1 if (sync_target_id and str(r.get("parent_id")) == sync_target_id) else 0,
            )

        ordered_frows = sorted(frows, key=_row_rank, reverse=True)
        seen_keys: set[tuple[bool, str]] = set()
        filtered: list[dict[str, Any]] = []
        for r in ordered_frows:
            r_uri = str(r.get("uri") or "").rstrip("/").casefold()
            if r_uri in loc_uris:
                continue
            r_is_dir = str(r.get("type") or "") in FOLDER_TYPES or bool((r.get("data") or {}).get("is_folder"))
            uri_tail = PurePosixPath(unquote(urlsplit(str(r.get("uri") or "")).path)).name
            r_name = (
                uri_tail
                if ((r_is_dir or str(r.get("type") or "") == "session") and uri_tail)
                else str(r.get("title") or uri_tail or r["id"])
            ).casefold()
            if r_is_dir and r_name in child_loc_names:
                continue
            k = (r_is_dir, r_name)
            if k in seen_keys:
                continue
            seen_keys.add(k)
            filtered.append(r)

        folder_entries_by_name: dict[str, dict[str, Any]] = {}
        for r in filtered:
            ent = _file_row_to_entry(r, location_id=loc_id, child_agg=sub_aggs.get(str(r["id"])))
            entries.append(ent)
            if ent["type"] == "folder":
                folder_entries_by_name[str(ent["name"]).casefold()] = ent
                ent_tail = PurePosixPath(unquote(urlsplit(str(ent.get("uri") or "")).path)).name
                if ent_tail:
                    folder_entries_by_name[ent_tail.casefold()] = ent

        # Roll up flat-ingested nested descendants (`'/' in rel`) into real or virtual immediate subfolders
        non_empty_prefixes = [(pid, pref) for pid, pref in parent_prefixes if pref]
        rollups = _flat_rollup_query(con, non_empty_prefixes)
        for rr in rollups:
            seg = str(rr["seg"])
            seg_fold = seg.casefold()
            if seg_fold in child_loc_names:
                continue
            existing = folder_entries_by_name.get(seg_fold)
            if existing is not None:
                _merge_flat_agg_into_folder(existing, rr)
            else:
                child_uri = f"{loc_uri}/{seg}" if loc_uri else seg
                if child_uri.rstrip("/").casefold() in loc_uris:
                    continue
                vf = _virtual_folder_entry(uri=child_uri, name=seg, inside=seg, location_id=loc_id, agg=rr)
                entries.append(vf)
                folder_entries_by_name[seg_fold] = vf
        return entries

    # Root level: either this host's child locations (`view='host'`) or grouped Catalog categories (`view='catalog'`)
    tops = children_of.get(None, [])
    if view == "host":
        host_uri = f"file://{host_name}"
        host_ids = {str(r["id"]) for r in tops if str(r.get("uri") or "").rstrip("/").casefold() == host_uri}
        selected = [r for hid in host_ids for r in children_of.get(hid, [])] or tops
        sel_aggs = _subtree_location_aggs(
            con,
            loc_by_id,
            [str(r["id"]) for r in selected],
            synced_map,
            refresh_connect=refresh_connect,
            children_map=desc_cmap,
        )
        return [
            _location_entry_dict(
                r,
                has_children=bool(children_of.get(str(r["id"]))),
                agg=sel_aggs.get(str(r["id"])),
                host_name=host_name,
                synced=synced_map.get(str(r["id"])),
            )
            for r in selected
        ]

    top_aggs = _subtree_location_aggs(
        con,
        loc_by_id,
        [str(r["id"]) for r in tops],
        synced_map,
        refresh_connect=refresh_connect,
        children_map=desc_cmap,
    )
    grouped: dict[str, list[dict[str, Any]]] = {"workstation": [], "server": [], "cloud": []}
    for r in tops:
        grouped[location_category(r)].append(r)

    group_stats: dict[str, dict[str, Any]] = {}
    for cat_key, _group_id, _group_title in CATALOG_GROUPS:
        members = grouped[cat_key]
        sibling_non_cat_descs: set[str] = set()
        for r in members:
            rid = str(r["id"])
            if rid not in cat_children:
                sibling_non_cat_descs.update(_descendant_location_ids(loc_by_id, rid, children_map=desc_cmap))
        m_aggs = [
            top_aggs[str(r["id"])]
            for r in members
            if str(r["id"]) in top_aggs
            and not (
                str(r["id"]) in cat_children
                and all(cid in sibling_non_cat_descs for cid in cat_children[str(r["id"])])
            )
        ]
        span_start: Any = None
        span_end: Any = None
        for a in m_aggs:
            span_start = _min_ts(span_start, a.get("span_start"))
            span_end = _max_ts(span_end, a.get("span_end"))
        group_stats[cat_key] = {
            "member_count": len(members),
            "files": sum(int(a.get("files") or 0) for a in m_aggs),
            "folders": sum(int(a.get("folders") or 0) for a in m_aggs),
            "bytes": sum(int(a.get("bytes") or 0) for a in m_aggs),
            "span": _serialize_span(span_start, span_end, is_photo=True),
        }
    return build_catalog_group_entries(group_stats)


def fileindexer_location(
    con: Any,
    location_id: str,
    *,
    host: str | None = None,
    refresh_connect: Callable[[], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
    """Return one Location row + `details` panel aggregates across its full subtree from `d26.fs.*`."""
    host_name = _local_host(host)
    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    synced_map = _load_synced_links(con)
    lid = _resolve_location_id(loc_by_id, location_id)
    row = loc_by_id[lid]
    has_children = any(r.get("parent_id") == lid for r in locs) or bool(_catalog_children_map(loc_by_id).get(lid))
    agg_summary = _subtree_location_aggs(
        con,
        loc_by_id,
        [lid],
        synced_map,
        include_types=True,
        refresh_connect=refresh_connect,
    ).get(lid) or {
        "has_direct_children": False,
        "folders": 0,
        "files": 0,
        "bytes": 0,
        "sessions": 0,
        "span_start": None,
        "span_end": None,
    }
    raw_tc = agg_summary.get("type_counts")
    if isinstance(raw_tc, Mapping):
        type_rows = [
            {"kind": k, "cnt": int(v)}
            for k, v in sorted(raw_tc.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))[:12]
            if int(v or 0) > 0
        ]
    else:
        desc_set = _descendant_location_ids(loc_by_id, lid)
        all_desc_ids: set[str] = set(desc_set)
        for d in desc_set:
            sinfo = synced_map.get(d)
            sid = str(sinfo["id"]) if sinfo and sinfo.get("id") else None
            if sid and sid in loc_by_id:
                all_desc_ids.update(_descendant_location_ids(loc_by_id, sid))
        desc_ids = sorted(all_desc_ids)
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
                  AND NOT coalesce((f.data->>'manual_ignore')::boolean, false)
                  AND """ + _visible_file_sql("f") + """
            )
            SELECT CASE
                       WHEN f.type = 'photo' AND lower(coalesce(f.kind, '')) = 'lrc_video' THEN 'video'
                       ELSE coalesce(f.type, 'file')
                   END AS kind,
                   count(*)::int AS cnt
            FROM folder_map fm
            JOIN ONLY fs.files f ON f.parent_id = fm.node_id
            WHERE """ + _visible_file_sql("f") + """
              AND NOT coalesce((f.data->>'manual_ignore')::boolean, false)
            GROUP BY 1
            ORDER BY 2 DESC, 1 ASC
            LIMIT 12
            """,
            (desc_ids, OUT_OF_SIGHT_MASK, list(FOLDER_TYPES)),
        )
    entry = _location_entry_dict(
        row,
        has_children=has_children,
        agg=agg_summary,
        host_name=host_name,
        synced=synced_map.get(lid),
    )
    entry["details"] = {
        "location_name": entry["name"],
        "display_name": entry["display_name"],
        "icon": entry["icon"],
        "icon_url": entry["icon_url"],
        "subtitle": entry.get("subtitle"),
        "display_hints": entry["display_hints"],
        "span": _serialize_span(agg_summary["span_start"], agg_summary["span_end"], is_photo=True),
        "folder_count": agg_summary["folders"],
        "file_count": agg_summary["files"],
        "total_size": agg_summary["bytes"],
        "session_count": agg_summary["sessions"],
        "recognized_sets": [f"{r['kind']}  {int(r['cnt']):,}" for r in type_rows],
        "special_kind": entry["special_kind"],
        "sync_provider": entry["sync_provider"],
        "synced_to": entry["synced_to"],
    }
    return entry


def fileindexer_folder(
    con: Any,
    folder_id: str,
    *,
    refresh_connect: Callable[[], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
    """Return one folder entry (real or virtual flat-URI) with recursive subtree counts and owning `file_location_id`."""
    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    synced_map = _load_synced_links(con)
    norm_id = str(folder_id or "").strip().rstrip("/")
    try:
        frow = _resolve_folder_row(con, folder_id)
    except LookupError:
        if "://" not in norm_id:
            raise
        low_id = norm_id.casefold()
        matched_loc = next(
            (r for r in locs if str(r.get("uri") or "").rstrip("/").casefold() == low_id),
            None,
        )
        if matched_loc is not None:
            lid = str(matched_loc["id"])
            agg = _subtree_location_aggs(
                con,
                loc_by_id,
                [lid],
                synced_map,
                refresh_connect=refresh_connect,
            ).get(lid) or {
                "folders": 0, "files": 0, "bytes": 0, "span_start": None, "span_end": None,
            }
            entry = _virtual_folder_entry(
                uri=str(matched_loc.get("uri") or norm_id).rstrip("/"),
                name=str(matched_loc.get("title") or PurePosixPath(unquote(urlsplit(norm_id).path)).name or lid),
                inside="",
                location_id=lid,
                agg=agg,
            )
            apply_display_hints(
                entry,
                resolve_location_display(
                    {
                        **matched_loc,
                        "uri": entry["uri"],
                        "special_kind": _special_kind_for(matched_loc, synced_map.get(lid)),
                        "synced_to": synced_map.get(lid),
                    }
                ),
                overwrite_display_name=True,
                overwrite_subtitle=True,
            )
            return entry
        owner_match = _find_owner_location_for_uri(locs, synced_map, norm_id)
        if owner_match is None:
            raise
        owner_loc_id, owner_prefix = owner_match
        parent_prefixes = _flat_parent_prefixes_for_folder(loc_by_id, synced_map, owner_loc_id, norm_id)
        summary = _flat_prefix_summary(con, parent_prefixes)
        if summary is None:
            raise
        rel = norm_id[len(owner_prefix) + 1:] if norm_id.casefold().startswith(owner_prefix.casefold() + "/") else ""
        name = PurePosixPath(unquote(urlsplit(norm_id).path)).name or rel or norm_id
        return _virtual_folder_entry(uri=norm_id, name=name, inside=rel, location_id=owner_loc_id, agg=summary)

    fid = str(frow["id"])
    owner_loc = _owner_location_id(con, loc_by_id, frow.get("parent_id"))
    aggs = _subtree_folder_aggs(con, [fid])
    entry = _file_row_to_entry(
        frow,
        location_id=owner_loc or str(frow.get("parent_id") or fid),
        child_agg=aggs.get(fid),
    )
    frow_uri = str(frow.get("uri") or "").rstrip("/")
    if entry["type"] == "folder" and frow_uri and owner_loc:
        parent_prefixes = _flat_parent_prefixes_for_folder(loc_by_id, synced_map, owner_loc, frow_uri)
        flat_summary = _flat_prefix_summary(con, parent_prefixes)
        if flat_summary is not None:
            _merge_flat_agg_into_folder(entry, flat_summary)
    return entry


def fileindexer_search(
    con: Any,
    q: str,
    *,
    location: str = "",
    kind: str = "",
    host: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Full-text search across `d26.fs.locations` and `d26.fs.files` (backed by GIN FTS `idx_fs_files_search_fts`)."""
    clean_q = str(q or "").strip()
    if not clean_q:
        raise ValueError("search query q must be non-empty")
    lim = max(1, min(500, int(limit)))
    off = max(0, int(offset))
    kind_clean = str(kind or "").strip()
    kind_low = kind_clean.casefold()
    host_name = _local_host(host)

    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    synced_map = _load_synced_links(con)
    loc_by_uri = {
        str(r.get("uri") or "").rstrip("/").casefold(): str(r["id"])
        for r in locs
        if r.get("uri")
    }
    children_of: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for r in locs:
        children_of[r.get("parent_id")].append(r)

    scope_ids: set[str] | None = None
    scope_uris: list[str] = []
    if location and str(location).strip():
        root_lid = _resolve_location_id(loc_by_id, str(location).strip())
        search_cmap = _build_location_children_map(loc_by_id)
        scope_ids = set(_descendant_location_ids(loc_by_id, root_lid, children_map=search_cmap))
        for sid_src in list(scope_ids):
            sinfo = synced_map.get(sid_src)
            sid = str(sinfo["id"]) if sinfo and sinfo.get("id") else None
            if sid and sid in loc_by_id:
                scope_ids.update(_descendant_location_ids(loc_by_id, sid, children_map=search_cmap))
        scope_uris = sorted({
            str(loc_by_id[i].get("uri") or "").rstrip("/").casefold()
            for i in scope_ids
            if loc_by_id.get(i) and loc_by_id[i].get("uri")
        })

    items: list[dict[str, Any]] = []
    loc_hits = 0
    if off == 0 and (not kind_low or kind_low == "location"):
        q_low = clean_q.casefold()
        max_loc_hits = min(20, lim)
        for r in locs:
            rid = str(r["id"])
            if scope_ids is not None and rid not in scope_ids:
                continue
            data = r.get("data") if isinstance(r.get("data"), Mapping) else {}
            if bool(data.get("manual_ignore")):
                continue
            hay = f"{r.get('title') or ''} {r.get('uri') or ''} {r.get('kind') or ''}".casefold()
            if q_low not in hay:
                continue
            items.append(
                _location_entry_dict(
                    r,
                    has_children=bool(children_of.get(rid)),
                    agg=None,
                    host_name=host_name,
                    synced=synced_map.get(rid),
                )
            )
            loc_hits += 1
            if loc_hits >= max_loc_hits:
                break

    remaining = lim - len(items)
    has_more = False
    has_alnum = bool(re.findall(r"[^\W_]+", clean_q))
    if remaining > 0 and kind_low != "location" and has_alnum:
        fts_vec = (
            "to_tsvector('simple', regexp_replace("
            "left(coalesce(title, '') || ' ' || coalesce(meta->>'uri', '') || ' ' || coalesce(data->>'member_path', ''), 16384), "
            "'[^[:alnum:]]+', ' ', 'g'))"
        )
        conds = [
            _visible_file_sql(),
            "NOT coalesce((data->>'manual_ignore')::boolean, false)",
            f"{fts_vec} @@ plainto_tsquery('simple', regexp_replace(%s, '[^[:alnum:]]+', ' ', 'g'))",
        ]
        params: list[Any] = [clean_q]
        if scope_uris:
            conds.append(
                "(lower(coalesce(meta->>'location_uri', '')) = ANY(%s::text[]) "
                "OR EXISTS (SELECT 1 FROM unnest(%s::text[]) p(u) WHERE left(lower(coalesce(meta->>'uri', '')), length(p.u) + 1) = p.u || '/'))"
            )
            params.extend((scope_uris, scope_uris))
        if kind_low:
            if kind_low == "folder":
                conds.append("(type = ANY(%s::text[]) OR coalesce((data->>'is_folder')::boolean, false))")
                params.append(list(FOLDER_TYPES))
            elif kind_low == "video":
                conds.append("(type = 'video' OR (type = 'photo' AND lower(coalesce(kind, '')) = 'lrc_video'))")
            else:
                conds.append("(lower(coalesce(type, '')) = %s OR lower(coalesce(kind, '')) = %s)")
                params.extend((kind_low, kind_low))
        params.extend((remaining + 1, off))
        frows = _exec_rows(
            con,
            f"""
            SELECT id::text AS id, parent_id::text AS parent_id, type, kind, title,
                   meta->>'uri' AS uri, lower(span) AS span_start, upper(span) AS span_end,
                   data, meta, updated
            FROM ONLY fs.files
            WHERE {" AND ".join(conds)}
            ORDER BY updated DESC NULLS LAST, id ASC
            LIMIT %s OFFSET %s
            """,
            params,
        )
        if len(frows) > remaining:
            has_more = True
            frows = frows[:remaining]
        for fr in frows:
            fmeta = fr.get("meta") if isinstance(fr.get("meta"), Mapping) else {}
            loc_uri = str(fmeta.get("location_uri") or "").rstrip("/").casefold()
            owner_lid = loc_by_uri.get(loc_uri) if loc_uri else None
            if not owner_lid and fr.get("uri"):
                owner_match = _find_owner_location_for_uri(locs, synced_map, str(fr["uri"]))
                if owner_match is not None:
                    owner_lid = owner_match[0]
            items.append(_file_row_to_entry(fr, location_id=owner_lid or str(fr.get("parent_id") or "")))

    return {
        "query": clean_q,
        "location": str(location).strip() or None,
        "kind": kind_clean or None,
        "limit": lim,
        "offset": off,
        "total": len(items),
        "has_more": has_more,
        "items": items,
    }


def list_ignored_uris(con: Any) -> list[str]:
    """Return all canonical URIs manually marked as ignored in `d26.fs.files` or `d26.fs.locations`."""
    rows = _exec_rows(
        con,
        """
        SELECT meta->>'uri' AS uri
        FROM ONLY fs.files
        WHERE coalesce((data->>'manual_ignore')::boolean, false)
          AND status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
          AND meta->>'uri' IS NOT NULL
        UNION
        SELECT meta->>'uri' AS uri
        FROM ONLY fs.locations
        WHERE coalesce((data->>'manual_ignore')::boolean, false)
          AND status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
          AND meta->>'uri' IS NOT NULL
        ORDER BY uri ASC
        """,
        (INACTIVE_MASK, INACTIVE_MASK),
    )
    return [str(r["uri"]).rstrip("/") for r in rows if r.get("uri")]


def _canonicalize_synced_uri(
    locs: Sequence[Mapping[str, Any]],
    synced_map: Mapping[str, Mapping[str, Any]],
    uri: str,
) -> str:
    """Map a local synced URI (e.g. `file://alex-pc/D:/TextLake/foo`) onto its canonical remote URI when synced."""
    clean = uri.strip().rstrip("/")
    low = clean.casefold()
    best: tuple[int, str, str] | None = None
    for loc in locs:
        lid = str(loc["id"])
        sinfo = synced_map.get(lid)
        if not sinfo or not sinfo.get("uri"):
            continue
        luri = str(loc.get("uri") or "").rstrip("/")
        if not luri:
            continue
        llow = luri.casefold()
        if low == llow or low.startswith(llow + "/"):
            if best is None or len(luri) > best[0]:
                best = (len(luri), luri, str(sinfo["uri"]).rstrip("/"))
    if best is None:
        return clean
    _, luri, ruri = best
    rel = clean[len(luri):]
    return f"{ruri}{rel}"


def set_folder_ignored(
    con: Any,
    *,
    uri: str,
    ignored: bool = True,
    location_id: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    """Manually mark or unmark a folder (or Location) as ignored in `d26.fs.*`.

    Creates a lightweight `fs.files` folder stub when ignoring a live folder not yet indexed, and maps synced local
    paths onto their canonical server/cloud URI so the rule applies consistently across workstations and server scans.
    """
    raw = str(uri or "").strip().rstrip("/")
    if not raw or "://" not in raw:
        raise ValueError(f"folder uri with scheme is required (got {uri!r})")

    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    synced_map = _load_synced_links(con)
    canonical = _canonicalize_synced_uri(locs, synced_map, raw)
    candidates = [canonical] if canonical == raw else [canonical, raw]

    loc_match = _exec_one(
        con,
        """
        SELECT id::text AS id, meta->>'uri' AS uri
        FROM ONLY fs.locations
        WHERE meta->>'uri' = ANY(%s::text[])
          AND status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
        LIMIT 1
        """,
        (candidates, INACTIVE_MASK),
    )
    if loc_match is not None:
        if ignored:
            con.execute(
                "UPDATE ONLY fs.locations SET data = coalesce(data, '{}'::jsonb) || '{\"manual_ignore\": true, \"ignored\": true}'::jsonb, updated = now() WHERE id = %s::uuid",
                (loc_match["id"],),
            )
        else:
            con.execute(
                "UPDATE ONLY fs.locations SET data = coalesce(data, '{}'::jsonb) - 'manual_ignore' - 'ignored', updated = now() WHERE id = %s::uuid",
                (loc_match["id"],),
            )
        invalidate_fileindexer_read_caches(_pg_cache_key(con))
        return {"ok": True, "id": str(loc_match["id"]), "uri": str(loc_match["uri"]), "ignored": bool(ignored), "target": "location"}

    file_match = _exec_one(
        con,
        """
        SELECT id::text AS id, meta->>'uri' AS uri
        FROM ONLY fs.files
        WHERE meta->>'uri' = ANY(%s::text[])
          AND status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
        ORDER BY (meta->>'uri' = %s) DESC
        LIMIT 1
        """,
        (candidates, INACTIVE_MASK, canonical),
    )
    if file_match is not None:
        if ignored:
            con.execute(
                "UPDATE ONLY fs.files SET data = coalesce(data, '{}'::jsonb) || '{\"manual_ignore\": true, \"ignored\": true}'::jsonb, updated = now() WHERE id = %s::uuid",
                (file_match["id"],),
            )
        else:
            con.execute(
                "UPDATE ONLY fs.files SET data = coalesce(data, '{}'::jsonb) - 'manual_ignore' - 'ignored', updated = now() WHERE id = %s::uuid",
                (file_match["id"],),
            )
        invalidate_fileindexer_read_caches(_pg_cache_key(con))
        return {"ok": True, "id": str(file_match["id"]), "uri": str(file_match["uri"]), "ignored": bool(ignored), "target": "folder"}

    if not ignored:
        return {"ok": True, "id": None, "uri": canonical, "ignored": False, "target": "folder"}

    # Resolve parent folder or owning Location for a live-only folder not yet indexed in d26
    parent_uri = canonical.rpartition("/")[0].rstrip("/")
    parent_id: str | None = None
    if parent_uri and not parent_uri.endswith("://"):
        pf = _exec_one(
            con,
            "SELECT id::text AS id FROM ONLY fs.files WHERE meta->>'uri' = %s AND status IS DISTINCT FROM 'rejected' AND (coalesce(flags, 0) & %s) = 0 LIMIT 1",
            (parent_uri, INACTIVE_MASK),
        )
        if pf is not None:
            parent_id = str(pf["id"])
        else:
            pl = _exec_one(
                con,
                "SELECT id::text AS id FROM ONLY fs.locations WHERE meta->>'uri' = %s AND status IS DISTINCT FROM 'rejected' AND (coalesce(flags, 0) & %s) = 0 LIMIT 1",
                (parent_uri, INACTIVE_MASK),
            )
            if pl is not None:
                parent_id = str(pl["id"])
    owner_match = _find_owner_location_for_uri(locs, synced_map, canonical)
    owner_uri = ""
    if owner_match is not None:
        owner_lid, owner_uri = owner_match
        if parent_id is None:
            parent_id = owner_lid
    elif location_id and location_id in loc_by_id:
        if parent_id is None:
            sinfo = synced_map.get(location_id)
            parent_id = str(sinfo["id"]) if sinfo and sinfo.get("id") in loc_by_id else location_id
        owner_uri = str((loc_by_id.get(parent_id or "") or {}).get("uri") or "").rstrip("/")

    rel_path = canonical[len(owner_uri) + 1:] if owner_uri and canonical.casefold().startswith(owner_uri.casefold() + "/") else ""
    dname = (name or "").strip() or unquote(canonical.rpartition("/")[2]) or canonical
    new_id = str(ShardUUID.create(Shard.FS_FILES))
    data_payload = {
        "is_folder": True,
        "is_container": True,
        "manual_ignore": True,
        "ignored": True,
        **({"rel_path": rel_path} if rel_path else {}),
    }
    meta_payload = {
        "display_name": dname,
        "uri": canonical,
        "managed_by": "fileindexer_ignore",
        **({"location_uri": owner_uri} if owner_uri else {}),
    }
    con.execute(
        """
        INSERT INTO fs.files (id, type, kind, status, flags, parent_id, data, meta)
        VALUES (%s::uuid, 'folder', 'ignored', 'active', 0, %s::uuid, %s::jsonb, %s::jsonb)
        """,
        (new_id, parent_id, json.dumps(data_payload), json.dumps(meta_payload)),
    )
    invalidate_fileindexer_read_caches(_pg_cache_key(con))
    return {"ok": True, "id": new_id, "uri": canonical, "ignored": True, "target": "folder"}


_DAGSTER_ACTIVE_STATUSES: frozenset[str] = frozenset({"STARTED", "STARTING", "QUEUED", "NOT_STARTED"})
_DAGSTER_FS_QUERY = """
{
  runsOrError(limit: 120) {
    ... on Runs {
      results {
        runId
        jobName
        status
        startTime
        endTime
        repositoryOrigin { repositoryLocationName }
      }
    }
  }
  repositoriesOrError {
    ... on RepositoryConnection {
      nodes {
        name
        location { name }
        schedules { name pipelineName cronSchedule scheduleState { status } }
      }
    }
  }
}
"""


def _fetch_dagster_fs_status(
    dagster_url: str = DEFAULT_DAGSTER_URL,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Fetch live `d26_fs` schedules and active/recent runs from Dagster GraphQL; surface errors explicitly."""
    import urllib.request

    base_url = str(dagster_url or DEFAULT_DAGSTER_URL).rstrip("/")
    result: dict[str, Any] = {
        "url": base_url,
        "error": None,
        "schedules": [],
        "active_runs": [],
        "recent_runs": [],
        "other_active_count": 0,
    }
    try:
        req = urllib.request.Request(
            f"{base_url}/graphql",
            data=json.dumps({"query": _DAGSTER_FS_QUERY}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - surface Dagster availability errors directly in payload
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    if payload.get("errors"):
        result["error"] = "; ".join(str(e.get("message") or e) for e in payload["errors"])
        return result

    data = payload.get("data") or {}
    schedules: list[dict[str, Any]] = []
    for node in (data.get("repositoriesOrError") or {}).get("nodes") or ():
        loc_name = str(((node.get("location") or {}).get("name")) or "")
        if loc_name != "d26_fs":
            continue
        for sch in node.get("schedules") or ():
            state = str(((sch.get("scheduleState") or {}).get("status")) or "UNKNOWN")
            schedules.append({
                "name": str(sch.get("name") or ""),
                "job_name": str(sch.get("pipelineName") or ""),
                "cron": str(sch.get("cronSchedule") or ""),
                "status": state,
            })
    schedules.sort(key=lambda s: s["name"])

    now_ts = datetime.now(timezone.utc).timestamp()
    active_runs: list[dict[str, Any]] = []
    recent_runs: list[dict[str, Any]] = []
    other_active = 0
    for run in (data.get("runsOrError") or {}).get("results") or ():
        loc_name = str(((run.get("repositoryOrigin") or {}).get("repositoryLocationName")) or "")
        status = str(run.get("status") or "UNKNOWN")
        if loc_name != "d26_fs":
            if status in _DAGSTER_ACTIVE_STATUSES:
                other_active += 1
            continue
        start_ts = run.get("startTime")
        end_ts = run.get("endTime")
        started_iso = (
            datetime.fromtimestamp(float(start_ts), tz=timezone.utc).isoformat()
            if isinstance(start_ts, (int, float))
            else None
        )
        ended_iso = (
            datetime.fromtimestamp(float(end_ts), tz=timezone.utc).isoformat()
            if isinstance(end_ts, (int, float))
            else None
        )
        duration_s: int | None = None
        if isinstance(start_ts, (int, float)):
            ref_end = float(end_ts) if isinstance(end_ts, (int, float)) else now_ts
            duration_s = max(0, int(ref_end - float(start_ts)))
        item = {
            "run_id": str(run.get("runId") or ""),
            "code_location": loc_name,
            "job_name": str(run.get("jobName") or ""),
            "status": status,
            "started_at": started_iso,
            "ended_at": ended_iso,
            "duration_s": duration_s,
        }
        if status in _DAGSTER_ACTIVE_STATUSES:
            active_runs.append(item)
        if len(recent_runs) < 15:
            recent_runs.append(item)

    result["schedules"] = schedules
    result["active_runs"] = active_runs
    result["recent_runs"] = recent_runs
    result["other_active_count"] = other_active
    return result


def fileindexer_progress(
    con: Any,
    *,
    dagster_url: str = DEFAULT_DAGSTER_URL,
    include_dagster: bool = True,
    refresh: bool = False,
    cache_key: Any = _UNSET,
    soft_ttl_s: float = FS_ROLLUP_SOFT_TTL_S,
    hard_ttl_s: float | None = None,
    refresh_connect: Callable[[], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
    """Unified backfill, indexing jobs, S1 share coverage, M365 progress, and workstation ingest status."""
    locs = _load_locations_rows(con)
    loc_by_id = {str(r["id"]): r for r in locs}
    synced_rows = _exec_rows(
        con,
        """
        SELECT from_id::text AS from_id, to_id::text AS to_id
        FROM ONLY fs.links
        WHERE type = 'synced_to'
          AND status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
          AND from_id IS NOT NULL AND to_id IS NOT NULL
        """,
        (INACTIVE_MASK,),
    )

    rollup_res = _get_fs_files_rollup_with_meta(
        con,
        refresh=refresh,
        cache_key=cache_key,
        soft_ttl_s=soft_ttl_s,
        hard_ttl_s=hard_ttl_s,
        refresh_connect=refresh_connect,
    )
    agg_rows = rollup_res.rollup["agg_rows"]

    receipt_rows = _exec_rows(
        con,
        """
        SELECT coalesce(meta->>'host', split_part(substring(meta->>'uri' FROM 8), '/', 1)) AS host,
               meta->>'uri' AS uri,
               data->>'gppufs_ingested_at' AS ingested_at,
               data->>'gppufs_rows' AS rows
        FROM ONLY fs.instances
        WHERE data ? 'gppufs_ingested_at'
          AND status IS DISTINCT FROM 'rejected'
          AND (coalesce(flags, 0) & %s) = 0
        ORDER BY data->>'gppufs_ingested_at' DESC
        LIMIT 100
        """,
        (INACTIVE_MASK,),
    )

    # Index aggregates by root_host, location_uri (casefolded), and s1_share
    by_root: dict[str, dict[str, Any]] = {}
    by_loc_uri: dict[str, dict[str, Any]] = {}
    by_s1_share: dict[str, dict[str, Any]] = {}

    def _acc(bucket: dict[str, dict[str, Any]], key: str, row: Mapping[str, Any]) -> None:
        if not key:
            return
        cur = bucket.get(key)
        nodes = int(row["nodes"] or 0)
        files = int(row["files"] or 0)
        bts = int(row["bytes"] or 0)
        upd = _iso_or_none(row.get("last_updated"))
        if cur is None:
            bucket[key] = {"nodes": nodes, "files": files, "bytes": bts, "last_updated": upd}
        else:
            cur["nodes"] += nodes
            cur["files"] += files
            cur["bytes"] += bts
            if upd and (not cur["last_updated"] or upd > cur["last_updated"]):
                cur["last_updated"] = upd

    for r in agg_rows:
        rh = str(r.get("root_host") or "").rstrip("/").casefold()
        lu = str(r.get("location_uri") or "").rstrip("/").casefold()
        sh = str(r.get("s1_share") or "")
        _acc(by_root, rh, r)
        if lu:
            _acc(by_loc_uri, lu, r)
        if sh:
            _acc(by_s1_share, sh, r)

    # Map synced_to mirrors onto top-level S1 shares
    s1_mirrors: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sr in synced_rows:
        src = loc_by_id.get(sr["from_id"])
        dst = loc_by_id.get(sr["to_id"])
        if not src or not dst:
            continue
        dst_uri = str(dst.get("uri") or "").rstrip("/")
        if not dst_uri.casefold().startswith("smb://s1.karel.in/"):
            continue
        share = dst_uri[len("smb://s1.karel.in/"):].split("/", 1)[0]
        src_uri = str(src.get("uri") or "").rstrip("/")
        m_agg = by_loc_uri.get(src_uri.casefold())
        if m_agg and m_agg["nodes"] > 0:
            s1_mirrors[share].append({
                "uri": src_uri,
                "nodes": m_agg["nodes"],
                "files": m_agg["files"],
                "bytes": m_agg["bytes"],
                "whole_share": dst_uri.casefold() == f"smb://s1.karel.in/{share}".casefold(),
            })

    # S1 share-by-share coverage
    s1_loc_by_share: dict[str, dict[str, Any]] = {}
    for loc in locs:
        uri = str(loc.get("uri") or "").rstrip("/")
        if not uri.casefold().startswith("smb://s1.karel.in/"):
            continue
        rest = uri[len("smb://s1.karel.in/"):]
        if "/" in rest or not rest:
            continue
        s1_loc_by_share[rest] = loc

    all_s1_shares = sorted(set(s1_loc_by_share) | set(by_s1_share))
    s1_shares_out: list[dict[str, Any]] = []
    sd_indexed_nodes = 0
    sd_effective_nodes = 0
    sd_server_nodes = 0
    s1_direct_files = 0
    s1_direct_bytes = 0
    s1_effective_bytes = 0

    for sh in all_s1_shares:
        loc = s1_loc_by_share.get(sh)
        data = (loc.get("data") if loc and isinstance(loc.get("data"), Mapping) else {}) or {}
        kind = str((loc.get("kind") if loc else None) or "smb_share")
        uri = str((loc.get("uri") if loc else None) or f"smb://s1.karel.in/{sh}").rstrip("/")
        raw_nc = data.get("node_count")
        server_nodes = int(raw_nc) if isinstance(raw_nc, (int, float)) and int(raw_nc) > 0 else None
        agg = by_s1_share.get(sh) or {"nodes": 0, "files": 0, "bytes": 0, "last_updated": None}
        idx_nodes = int(agg["nodes"])
        idx_files = int(agg["files"])
        idx_bytes = int(agg["bytes"])

        mirrors = s1_mirrors.get(sh) or []
        whole_mirror_nodes = max((m["nodes"] for m in mirrors if m["whole_share"]), default=0)
        whole_mirror_bytes = max((m["bytes"] for m in mirrors if m["whole_share"]), default=0)
        eff_nodes = max(idx_nodes, whole_mirror_nodes)
        eff_bytes = max(idx_bytes, whole_mirror_bytes)

        pct_nodes = round(min(100.0, 100.0 * idx_nodes / server_nodes), 1) if server_nodes else None
        eff_pct = round(min(100.0, 100.0 * eff_nodes / server_nodes), 1) if server_nodes else None

        s1_direct_files += idx_files
        s1_direct_bytes += idx_bytes
        s1_effective_bytes += eff_bytes
        if server_nodes:
            sd_server_nodes += server_nodes
            sd_indexed_nodes += min(idx_nodes, server_nodes)
            sd_effective_nodes += min(eff_nodes, server_nodes)

        s1_shares_out.append({
            "share": sh,
            "uri": uri,
            "kind": kind,
            "indexed_nodes": idx_nodes,
            "indexed_files": idx_files,
            "indexed_bytes": idx_bytes,
            "server_nodes": server_nodes,
            "pct_nodes": pct_nodes,
            "mirror_nodes": whole_mirror_nodes,
            "mirror_bytes": whole_mirror_bytes,
            "effective_nodes": eff_nodes,
            "effective_pct_nodes": eff_pct,
            "mirrors": [m["uri"] for m in mirrors],
            "last_updated": agg["last_updated"],
        })

    s1_shares_out.sort(
        key=lambda x: (
            0 if x["server_nodes"] else 1,
            -(x["effective_pct_nodes"] if x["effective_pct_nodes"] is not None else -1.0),
            -(x["server_nodes"] or x["indexed_bytes"] or 0),
            x["share"].casefold(),
        )
    )

    # M365 tenant & SharePoint/OneDrive drive coverage
    m365_tenants_map: dict[str, dict[str, Any]] = {}
    for loc in locs:
        uri = str(loc.get("uri") or "").rstrip("/")
        if not uri.casefold().startswith("m365://"):
            continue
        tenant = urlsplit(uri).netloc.casefold()
        if not tenant:
            continue
        entry = m365_tenants_map.setdefault(tenant, {
            "tenant": tenant,
            "uri": f"m365://{tenant}",
            "drives_total": 0,
            "drives_indexed": 0,
            "drives_with_files": 0,
            "files": 0,
            "bytes": 0,
            "last_updated": None,
        })
        kind = str(loc.get("kind") or "").casefold()
        if kind in ("m365_sharepoint_drive", "m365_onedrive"):
            entry["drives_total"] += 1
            d_agg = by_loc_uri.get(uri.casefold())
            if d_agg and d_agg["nodes"] > 0:
                entry["drives_indexed"] += 1
                if d_agg["files"] > 0:
                    entry["drives_with_files"] += 1
    m365_out: list[dict[str, Any]] = []
    for tenant, entry in sorted(m365_tenants_map.items()):
        r_agg = by_root.get(f"m365://{tenant}") or {"files": 0, "bytes": 0, "last_updated": None}
        entry["files"] = int(r_agg["files"])
        entry["bytes"] = int(r_agg["bytes"])
        entry["last_updated"] = r_agg["last_updated"]
        entry["pct_drives"] = (
            round(100.0 * entry["drives_indexed"] / entry["drives_total"], 1)
            if entry["drives_total"] > 0
            else None
        )
        m365_out.append(entry)

    # Latest gppufs push receipts per host
    host_last_ingest: dict[str, str] = {}
    host_ingest_roots: dict[str, set[str]] = defaultdict(set)
    recent_ingests: list[dict[str, Any]] = []
    for rec in receipt_rows:
        h = str(rec.get("host") or "").strip().split(".")[0].casefold()
        uri = str(rec.get("uri") or "").rstrip("/")
        ing_at = str(rec.get("ingested_at") or "")
        rows_raw = rec.get("rows")
        rows_int = int(rows_raw) if isinstance(rows_raw, (int, float)) or (isinstance(rows_raw, str) and rows_raw.isdigit()) else None
        if h and ing_at:
            if h not in host_last_ingest or ing_at > host_last_ingest[h]:
                host_last_ingest[h] = ing_at
            if uri:
                host_ingest_roots[h].add(uri)
        if len(recent_ingests) < 20:
            recent_ingests.append({
                "host": h or None,
                "uri": uri,
                "ingested_at": ing_at,
                "rows": rows_int,
            })

    # Build descendant URI sets per top-level location so multi-scheme roots (e.g. openviking:// -> viking://*)
    # and catalog-linked libraries (e.g. lrc:// catalog referenced by E:/Photos via data.catalog_uri) aggregate cleanly
    children_by_parent: dict[str, list[str]] = defaultdict(list)
    loc_id_by_uri: dict[str, str] = {
        str(loc.get("uri") or "").rstrip("/").casefold(): str(loc["id"])
        for loc in locs
        if loc.get("uri")
    }
    for loc in locs:
        lid = str(loc["id"])
        pid = str(loc.get("parent_id") or "")
        if pid and pid in loc_by_id:
            children_by_parent[pid].append(lid)
        data = loc.get("data") if isinstance(loc.get("data"), Mapping) else {}
        cat_uri = str(data.get("catalog_uri") or "").rstrip("/").casefold()
        cat_id = loc_id_by_uri.get(cat_uri) if cat_uri else None
        if cat_id and cat_id != lid and lid not in children_by_parent[cat_id]:
            children_by_parent[cat_id].append(lid)
    for sr in synced_rows:
        fid = str(sr.get("from_id") or "")
        tid = str(sr.get("to_id") or "")
        if fid and tid and fid != tid and fid in loc_by_id and tid in loc_by_id:
            if tid not in children_by_parent[fid]:
                children_by_parent[fid].append(tid)

    def _descendant_uris(root_id: str) -> list[str]:
        out: list[str] = []
        stack = [root_id]
        seen: set[str] = set()
        while stack:
            cid = stack.pop()
            if cid in seen:
                continue
            seen.add(cid)
            cloc = loc_by_id.get(cid)
            if cloc and cloc.get("uri"):
                out.append(str(cloc["uri"]).rstrip("/").casefold())
            stack.extend(children_by_parent.get(cid) or ())
        return out

    # Top-level Locations summary (Workstations, Servers, Clouds)
    cat_rank = {"workstation": 0, "server": 1, "cloud": 2}
    top_locs_out: list[dict[str, Any]] = []
    for loc in locs:
        if loc.get("parent_id") and str(loc["parent_id"]) in loc_by_id:
            continue
        uri = str(loc.get("uri") or "").rstrip("/")
        if not uri:
            continue
        cat = location_category(loc)
        root_key = uri.casefold()
        r_agg = by_root.get(root_key)
        if not r_agg or (r_agg["nodes"] == 0 and r_agg["files"] == 0):
            desc_uris = _descendant_uris(str(loc["id"]))
            matched_nodes = matched_files = matched_bytes = 0
            matched_upd: str | None = None
            for lu_key, l_agg in by_loc_uri.items():
                if any(lu_key == du or lu_key.startswith(du + "/") for du in desc_uris):
                    matched_nodes += int(l_agg["nodes"])
                    matched_files += int(l_agg["files"])
                    matched_bytes += int(l_agg["bytes"])
                    lu_upd = l_agg.get("last_updated")
                    if lu_upd and (not matched_upd or lu_upd > matched_upd):
                        matched_upd = lu_upd
            r_agg = {"nodes": matched_nodes, "files": matched_files, "bytes": matched_bytes, "last_updated": matched_upd}
        parsed_u = urlsplit(uri)
        scheme = parsed_u.scheme.casefold()
        host_key = str(parsed_u.netloc or "").split(".")[0].casefold()
        has_host_ingest = scheme in ("file", "smb")
        top_locs_out.append({
            "category": cat,
            "id": str(loc["id"]),
            "name": str(loc.get("title") or host_key or uri),
            "uri": uri,
            "kind": str(loc.get("kind") or loc.get("type") or "location"),
            "indexed": int(r_agg["files"]) > 0 or int(r_agg["nodes"]) > 0,
            "files": int(r_agg["files"]),
            "bytes": int(r_agg["bytes"]),
            "last_updated": r_agg["last_updated"],
            "last_ingest_at": host_last_ingest.get(host_key) if has_host_ingest else None,
            "ingest_roots": len(host_ingest_roots.get(host_key) or ()) if has_host_ingest else 0,
        })
    top_locs_out.sort(key=lambda x: (cat_rank.get(x["category"], 9), x["name"].casefold()))

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cached_at": rollup_res.cached_at,
        "stale": rollup_res.stale,
        "refreshing": rollup_res.refreshing,
        "refresh_error": rollup_res.refresh_error,
        "dagster": _fetch_dagster_fs_status(dagster_url) if include_dagster else {
            "url": dagster_url,
            "error": None,
            "schedules": [],
            "active_runs": [],
            "recent_runs": [],
            "other_active_count": 0,
        },
        "s1": {
            "sd_indexed_nodes": sd_indexed_nodes,
            "sd_effective_nodes": sd_effective_nodes,
            "sd_server_nodes": sd_server_nodes,
            "sd_pct_nodes": round(100.0 * sd_indexed_nodes / sd_server_nodes, 2) if sd_server_nodes else None,
            "sd_effective_pct_nodes": round(100.0 * sd_effective_nodes / sd_server_nodes, 2) if sd_server_nodes else None,
            "direct_files": s1_direct_files,
            "direct_bytes": s1_direct_bytes,
            "effective_bytes": s1_effective_bytes,
            "shares_registered": len(s1_loc_by_share),
            "shares_with_files": sum(1 for s in s1_shares_out if s["indexed_files"] > 0 or s["mirror_nodes"] > 0),
            "shares": s1_shares_out,
        },
        "m365": m365_out,
        "locations": top_locs_out,
        "recent_ingests": recent_ingests,
    }


def register_fileindexer_routes(
    app: Any,
    connect: Callable[[], AbstractContextManager[Any]],
    *,
    prefix: str = DEFAULT_ROUTE_PREFIX,
) -> None:
    """Mount the shared FileIndexer API routes onto any FastAPI app over Postgres `d26.fs.*`."""
    from fastapi import Body, HTTPException, Query

    base = "/" + prefix.strip("/")
    _pg_probe: dict[str, Any] = {"key": _UNSET}

    def _commit_if_writable(con: Any) -> None:
        if not getattr(con, "autocommit", False) and not _is_readonly_conn(con):
            commit_fn = getattr(con, "commit", None)
            if callable(commit_fn):
                commit_fn()

    def _resolve_app_db_key() -> str | None:
        cur = _pg_probe["key"]
        if cur is not _UNSET:
            return cur
        with connect() as probe_con:
            key = _pg_cache_key(probe_con)
        _pg_probe["key"] = key
        return key

    def _load_locations_cached(*, refresh: bool = False) -> dict[str, Any]:
        db_key = _resolve_app_db_key()
        if db_key is None:
            with connect() as con:
                return list_fs_locations(con)

        def _loader() -> tuple[tuple[Any, ...] | None, dict[str, Any]]:
            with connect() as con:
                wm = _fs_locations_watermark(con)
                payload = list_fs_locations(con)
                return wm, payload

        def _wm() -> tuple[Any, ...] | None:
            with connect() as con:
                return _fs_locations_watermark(con)

        return _fi_swr_get_or_compute(
            db_key,
            "locations",
            loader=_loader,
            watermark_loader=_wm,
            soft_ttl_s=FS_READ_CACHE_SOFT_TTL_S,
            hard_ttl_s=FS_READ_CACHE_HARD_TTL_S,
            refresh=refresh,
        )

    def _load_children_root_cached(
        *,
        view: str,
        host: str | None,
        limit: int,
        refresh: bool = False,
    ) -> list[dict[str, Any]]:
        db_key = _resolve_app_db_key()
        if db_key is None:
            with connect() as con:
                res = fileindexer_children(
                    con,
                    location="",
                    folder="",
                    view=view,
                    host=host,
                    limit=limit,
                    refresh_connect=connect,
                )
                _commit_if_writable(con)
                return res

        norm_view = str(view or "host").strip().lower()
        norm_host = _local_host(host) if norm_view == "host" else ""

        def _loader() -> tuple[tuple[Any, ...] | None, list[dict[str, Any]]]:
            with connect() as con:
                wm = _fs_locations_watermark(con)
                res = fileindexer_children(
                    con,
                    location="",
                    folder="",
                    view=view,
                    host=host,
                    limit=limit,
                    refresh_connect=connect,
                )
                _commit_if_writable(con)
                return wm, res

        def _wm() -> tuple[Any, ...] | None:
            with connect() as con:
                return _fs_locations_watermark(con)

        return _fi_swr_get_or_compute(
            db_key,
            ("children_root", norm_view, norm_host),
            loader=_loader,
            watermark_loader=_wm,
            soft_ttl_s=FS_READ_CACHE_SOFT_TTL_S,
            hard_ttl_s=FS_READ_CACHE_HARD_TTL_S,
            refresh=refresh,
        )

    def _ignored_uri_item(uri: str) -> dict[str, Any]:
        tail = PurePosixPath(unquote(urlsplit(uri).path)).name or uri
        item: dict[str, Any] = {
            "id": uri,
            "uri": uri,
            "title": uri,
            "type": "folder",
            "status": "ignored",
        }
        apply_display_hints(
            item,
            resolve_file_display(
                {
                    "id": uri,
                    "type": "folder",
                    "status": "ignored",
                    "title": tail,
                    "uri": uri,
                    "is_folder": True,
                }
            ),
            overwrite_display_name=True,
            overwrite_subtitle=True,
        )
        return item

    def _load_ignored_cached(*, refresh: bool = False) -> dict[str, Any]:
        db_key = _resolve_app_db_key()
        if db_key is None:
            with connect() as con:
                uris = list_ignored_uris(con)
                return {
                    "total": len(uris),
                    "uris": uris,
                    "items": [_ignored_uri_item(u) for u in uris],
                }

        def _loader() -> tuple[tuple[Any, ...] | None, dict[str, Any]]:
            with connect() as con:
                wm = _fs_ignored_watermark(con)
                uris = list_ignored_uris(con)
                payload = {
                    "total": len(uris),
                    "uris": uris,
                    "items": [_ignored_uri_item(u) for u in uris],
                }
                return wm, payload

        def _wm() -> tuple[Any, ...] | None:
            with connect() as con:
                return _fs_ignored_watermark(con)

        return _fi_swr_get_or_compute(
            db_key,
            "ignored",
            loader=_loader,
            watermark_loader=_wm,
            soft_ttl_s=FS_IGNORED_CACHE_SOFT_TTL_S,
            hard_ttl_s=FS_IGNORED_CACHE_HARD_TTL_S,
            refresh=refresh,
        )

    @app.get(f"{base}/locations")
    def fi_locations(
        limit: int | None = Query(None, ge=1, le=5000),
        offset: int = Query(0, ge=0),
        refresh: bool = False,
    ) -> dict[str, Any]:
        full = _load_locations_cached(refresh=refresh)
        if limit is None and offset == 0:
            return full
        all_items = full.get("items") or []
        sliced = all_items[offset : offset + limit] if limit is not None else all_items[offset:]
        return {"total": int(full.get("total", len(all_items))), "items": sliced}

    @app.get(f"{base}/stats")
    def fi_stats(refresh: bool = False) -> dict[str, Any]:
        with connect() as con:
            res = fileindexer_stats(con, refresh=refresh, refresh_connect=connect)
            _commit_if_writable(con)
            return res

    @app.get(f"{base}/progress")
    def fi_progress(include_dagster: bool = True, refresh: bool = False) -> dict[str, Any]:
        with connect() as con:
            res = fileindexer_progress(
                con,
                include_dagster=include_dagster,
                refresh=refresh,
                refresh_connect=connect,
            )
            _commit_if_writable(con)
            return res

    def _warm_fileindexer_rollup() -> None:
        with connect() as con:
            _get_fs_files_rollup(con, refresh=False, refresh_connect=connect)
            _commit_if_writable(con)

    def _warm_fileindexer_catalog() -> None:
        _load_locations_cached(refresh=False)
        _load_children_root_cached(view="catalog", host=None, limit=500, refresh=False)
        _load_ignored_cached(refresh=False)
        db_key = _pg_probe["key"]
        touch_fileindexer_read_caches(None if db_key is _UNSET else db_key)

    def _invalidate_fileindexer_caches() -> None:
        db_key = _pg_probe["key"]
        if db_key is _UNSET or db_key is None:
            invalidate_fileindexer_read_caches()
        else:
            invalidate_fileindexer_read_caches(db_key)

    def _mark_fileindexer_caches_stale() -> None:
        db_key = _pg_probe["key"]
        if db_key is _UNSET or db_key is None:
            mark_fileindexer_read_caches_stale()
        else:
            mark_fileindexer_read_caches_stale(db_key)

    state = getattr(app, "state", None)
    if state is not None:
        state.warm_fileindexer_progress = _warm_fileindexer_rollup
        state.warm_fileindexer_catalog = _warm_fileindexer_catalog
        state.invalidate_fileindexer_caches = _invalidate_fileindexer_caches
        state.mark_fileindexer_caches_stale = _mark_fileindexer_caches_stale

    @app.get(f"{base}/children")
    def fi_children(
        location: str = "",
        folder: str = "",
        view: str = "host",
        host: str | None = None,
        limit: int = Query(500, ge=1, le=2000),
        refresh: bool = False,
    ) -> list[dict[str, Any]]:
        try:
            if not location and not folder:
                return _load_children_root_cached(view=view, host=host, limit=limit, refresh=refresh)
            with connect() as con:
                res = fileindexer_children(
                    con,
                    location=location,
                    folder=folder,
                    view=view,
                    host=host,
                    limit=limit,
                    refresh_connect=connect,
                )
                _commit_if_writable(con)
                return res
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(f"{base}/location/{{location_id}}")
    def fi_location(location_id: str, host: str | None = None) -> dict[str, Any]:
        try:
            with connect() as con:
                res = fileindexer_location(con, location_id, host=host, refresh_connect=connect)
                _commit_if_writable(con)
                return res
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(f"{base}/folder")
    def fi_folder(id: str = Query(...)) -> dict[str, Any]:
        try:
            with connect() as con:
                res = fileindexer_folder(con, id, refresh_connect=connect)
                _commit_if_writable(con)
                return res
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(f"{base}/search")
    def fi_search(
        q: str = Query(..., min_length=1),
        location: str = "",
        kind: str = "",
        host: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        try:
            with connect() as con:
                return fileindexer_search(
                    con,
                    q,
                    location=location,
                    kind=kind,
                    host=host,
                    limit=limit,
                    offset=offset,
                )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get(f"{base}/ignored")
    def fi_ignored(
        limit: int | None = Query(None, ge=1, le=5000),
        offset: int = Query(0, ge=0),
        refresh: bool = False,
    ) -> dict[str, Any]:
        full = _load_ignored_cached(refresh=refresh)
        if limit is None and offset == 0:
            return full
        uris = full.get("uris") or []
        items = full.get("items") or []
        end = offset + limit if limit is not None else None
        return {
            "total": int(full.get("total", len(uris))),
            "uris": uris[offset:end],
            "items": items[offset:end],
        }

    @app.post(f"{base}/ignore")
    def fi_set_ignore(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            uri = str(payload.get("uri") or "")
            ignored = bool(payload.get("ignored", True))
            loc_id = str(payload["location_id"]) if payload.get("location_id") else None
            name = str(payload["name"]) if payload.get("name") else None
            with connect() as con:
                if getattr(con, "autocommit", False):
                    with con.transaction():
                        res = set_folder_ignored(con, uri=uri, ignored=ignored, location_id=loc_id, name=name)
                else:
                    res = set_folder_ignored(con, uri=uri, ignored=ignored, location_id=loc_id, name=name)
                    con.commit()
            _invalidate_fileindexer_caches()
            return res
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
        return psycopg.connect(dsn, row_factory=dict_row, options="-c jit=off")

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

    def file_indexer_stats(self, *, refresh: bool = False) -> dict[str, Any]:
        params = {"refresh": "true"} if refresh else None
        return dict(self._get(f"{self.prefix}/stats", params=params))

    def file_indexer_progress(self, *, include_dagster: bool = True, refresh: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {"include_dagster": "true" if include_dagster else "false"}
        if refresh:
            params["refresh"] = "true"
        return dict(self._get(f"{self.prefix}/progress", params=params))

    def file_indexer_children(self, location: str = "", folder: str = "", view: str = "host") -> list[dict[str, Any]]:
        rows = self._get(
            f"{self.prefix}/children",
            params={"location": location, "folder": folder, "view": view, "host": self.host},
        )
        return _hydrate_entry_spans(rows)

    def file_indexer_location(self, location_id: str) -> dict[str, Any]:
        row = self._get(f"{self.prefix}/location/{location_id}", params={"host": self.host})
        return _hydrate_entry_spans(row)

    def file_indexer_search(
        self,
        q: str,
        *,
        location: str = "",
        kind: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        data = dict(
            self._get(
                f"{self.prefix}/search",
                params={
                    "q": q,
                    "location": location,
                    "kind": kind,
                    "host": self.host,
                    "limit": int(limit),
                    "offset": int(offset),
                },
            )
        )
        if isinstance(data.get("items"), list):
            data["items"] = _hydrate_entry_spans(data["items"])
        return data

    def _post(self, path: str, *, payload: Mapping[str, Any]) -> Any:
        if self._injected is not None:
            resp = self._injected.request("POST", path, json=dict(payload))
        else:
            import httpx

            with httpx.Client(base_url=self._origin, timeout=self._timeout) as cli:
                resp = cli.request("POST", path, json=dict(payload))
        if resp.status_code >= 400:
            raise RuntimeError(f"POST {self._origin}{path}: {resp.status_code} {resp.text[:500]}")
        return resp.json()

    def file_indexer_folder(self, folder_id: str) -> dict[str, Any]:
        row = self._get(f"{self.prefix}/folder", params={"id": folder_id})
        return _hydrate_entry_spans(row)

    def file_indexer_ignored(self) -> list[str]:
        data = self._get(f"{self.prefix}/ignored")
        return list(data.get("uris") or ()) if isinstance(data, Mapping) else list(data or ())

    def set_folder_ignored(
        self,
        uri: str,
        *,
        ignored: bool = True,
        location_id: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"uri": uri, "ignored": bool(ignored)}
        if location_id:
            body["location_id"] = location_id
        if name:
            body["name"] = name
        return dict(self._post(f"{self.prefix}/ignore", payload=body))
