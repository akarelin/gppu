"""Virtual read-only fsspec filesystem strictly over Postgres `d26.fs.*` (LD 0.4.0 shard `0x10`).

Browses locations, folders, files, and archive contents (including SharePoint & OneDrive archives)
directly from `d26` (`fs.locations`, `fs.files`, `fs.instances`, `fs.links`) with:
- ZERO live calls to Microsoft Graph / SharePoint / external services
- ZERO archive downloads or extractions
- ZERO colocated `.gppufs.sqlite` sidecar files

Supports both virtual hierarchy paths (`/karelin/SharePoint/.../bundle.zip/dir/file.txt`) and
canonical URIs (`m365://karelin/sharepoint/.../bundle.zip/dir/file.txt`, `file://alex-pc/D:/Dev/...`,
`d26://...`), follows `fs.links` (`synced_to`) transparently so synced local roots show their
canonical cloud children, and plugs directly into `fsspec` (`fsspec.filesystem('d26')`) and
`gppu.fs.vfs.DesktopFileSystem` / `mount()`.
"""

from __future__ import annotations

import os
import posixpath
import socket
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Protocol

from fsspec import AbstractFileSystem, register_implementation

from ..core import Flags
from ..gppu import glob
from .archives import _win_long_path, is_offline_placeholder

OUT_OF_SIGHT_MASK: int = int(Flags.SYSTEM | Flags.DELETED | Flags.HIDDEN | Flags.ARCHIVED)  # 30 (Flags.RO = 1 stays visible)
CONTAINER_TYPES: frozenset[str] = frozenset(
    {"folder", "repo", "project_folder", "projects", "work", "sessionfolder", "archive"}
)


def _iso_to_epoch(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _is_archive_row(row: dict[str, Any]) -> bool:
    data = row.get("data") or {}
    return row.get("type") == "archive" or bool(data.get("is_archive"))


def _is_folder_row(row: dict[str, Any]) -> bool:
    data = row.get("data") or {}
    if _is_archive_row(row):
        return False
    return bool(data.get("is_folder")) or row.get("type") in (
        "folder",
        "repo",
        "project_folder",
        "projects",
        "work",
        "sessionfolder",
    )


class D26FsStore(Protocol):
    """Read-only storage interface over LD 0.4.0 `d26.fs.*` tables."""

    def get_locations(self, *, include_hidden: bool = False) -> list[dict[str, Any]]: ...
    def get_synced_links(self) -> dict[str, str]: ...
    def get_file_by_id(self, record_id: str) -> dict[str, Any] | None: ...
    def get_file_by_uri(self, uri: str) -> dict[str, Any] | None: ...
    def get_children(self, parent_id: str, *, include_hidden: bool = False) -> list[dict[str, Any]]: ...
    def get_descendants(
        self, root_ids: list[str], *, maxdepth: int | None = None, include_hidden: bool = False
    ) -> list[dict[str, Any]]: ...
    def get_instances(self, file_id: str) -> list[dict[str, Any]]: ...
    def search_files(
        self,
        query: str,
        *,
        under_uri: str | None = None,
        in_archive: bool | None = None,
        ld_type: str | None = None,
        limit: int = 100,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]: ...
    def list_archives(
        self,
        *,
        under_uri: str | None = None,
        scheme: str | None = None,
        indexed_only: bool = False,
        limit: int = 200,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]: ...


class PostgresD26FsStore:
    """Postgres implementation of `D26FsStore` querying `d26.fs.*` strictly read-only."""

    def __init__(self, dsn: str) -> None:
        if not dsn:
            raise ValueError("Postgres DSN for d26 is required")
        self.dsn = dsn

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        try:
            import psycopg
            from psycopg.rows import dict_row

            con = psycopg.connect(self.dsn, row_factory=dict_row, autocommit=True)
            try:
                with con.cursor() as cur:
                    yield cur
            finally:
                con.close()
            return
        except ImportError:
            pass

        import psycopg2
        from psycopg2.extras import RealDictCursor

        con = psycopg2.connect(self.dsn)
        con.autocommit = True
        try:
            with con.cursor(cursor_factory=RealDictCursor) as cur:
                yield cur
        finally:
            con.close()

    @staticmethod
    def _vis(alias: str, include_hidden: bool) -> str:
        if include_hidden:
            return f"({alias}.status IS DISTINCT FROM 'rejected' AND (coalesce({alias}.flags, 0) & 4) = 0)"
        return f"({alias}.status IS DISTINCT FROM 'rejected' AND (coalesce({alias}.flags, 0) & {OUT_OF_SIGHT_MASK}) = 0)"

    def get_locations(self, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        vis = self._vis("l", include_hidden)
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT l.id::text AS id,
                       l.parent_id::text AS parent_id,
                       l.type,
                       l.kind,
                       l.status,
                       l.flags,
                       l.title,
                       l.meta->>'uri' AS uri,
                       l.data,
                       l.meta,
                       l.created,
                       l.updated
                FROM ONLY fs.locations l
                WHERE {vis}
                ORDER BY l.title ASC NULLS LAST, l.id ASC
                """
            )
            return [dict(r) for r in cur.fetchall()]

    def get_synced_links(self) -> dict[str, str]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT from_id::text AS from_id, to_id::text AS to_id
                FROM ONLY fs.links
                WHERE type = 'synced_to'
                  AND status IS DISTINCT FROM 'rejected'
                  AND (coalesce(flags, 0) & 4) = 0
                  AND from_id IS NOT NULL
                  AND to_id IS NOT NULL
                """
            )
            return {str(r["from_id"]): str(r["to_id"]) for r in cur.fetchall()}

    def get_file_by_id(self, record_id: str) -> dict[str, Any] | None:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT f.id::text AS id,
                       f.parent_id::text AS parent_id,
                       f.type,
                       f.kind,
                       f.status,
                       f.flags,
                       f.title,
                       f.meta->>'uri' AS uri,
                       lower(f.span) AS span_start,
                       upper(f.span) AS span_end,
                       f.data,
                       f.meta,
                       f.created,
                       f.updated
                FROM ONLY fs.files f
                WHERE f.id = %s::uuid
                """,
                (record_id,),
            )
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def get_file_by_uri(self, uri: str) -> dict[str, Any] | None:
        clean = uri.rstrip("/")
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT f.id::text AS id,
                       f.parent_id::text AS parent_id,
                       f.type,
                       f.kind,
                       f.status,
                       f.flags,
                       f.title,
                       f.meta->>'uri' AS uri,
                       lower(f.span) AS span_start,
                       upper(f.span) AS span_end,
                       f.data,
                       f.meta,
                       f.created,
                       f.updated
                FROM ONLY fs.files f
                WHERE f.meta->>'uri' = %s
                  AND f.status IS DISTINCT FROM 'rejected'
                  AND (coalesce(f.flags, 0) & 4) = 0
                LIMIT 1
                """,
                (clean,),
            )
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def get_children(self, parent_id: str, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        vis = self._vis("f", include_hidden)
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT f.id::text AS id,
                       f.parent_id::text AS parent_id,
                       f.type,
                       f.kind,
                       f.status,
                       f.flags,
                       f.title,
                       f.meta->>'uri' AS uri,
                       lower(f.span) AS span_start,
                       upper(f.span) AS span_end,
                       f.data,
                       f.meta,
                       f.created,
                       f.updated
                FROM ONLY fs.files f
                WHERE f.parent_id = %s::uuid
                  AND {vis}
                ORDER BY
                    CASE
                        WHEN f.type IN ('folder', 'repo', 'project_folder', 'projects', 'work', 'sessionfolder')
                             OR coalesce((f.data->>'is_folder')::boolean, false) THEN 0
                        WHEN f.type = 'archive' OR coalesce((f.data->>'is_archive')::boolean, false) THEN 1
                        ELSE 2
                    END ASC,
                    lower(coalesce(f.title, '')) ASC,
                    f.id ASC
                """,
                (parent_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def get_descendants(
        self,
        root_ids: list[str],
        *,
        maxdepth: int | None = None,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        if not root_ids:
            return []
        vis = self._vis("f", include_hidden)
        depth_clause = "AND t.depth < %s" if maxdepth is not None else ""
        params: list[Any] = [root_ids]
        if maxdepth is not None:
            params.append(int(maxdepth))
        with self._cursor() as cur:
            cur.execute(
                f"""
                WITH RECURSIVE tree AS (
                    SELECT f.id, f.parent_id, f.type, f.kind, f.status, f.flags, f.title,
                           f.meta->>'uri' AS uri,
                           lower(f.span) AS span_start,
                           upper(f.span) AS span_end,
                           f.data, f.meta, f.created, f.updated,
                           1 AS depth
                    FROM ONLY fs.files f
                    WHERE f.parent_id = ANY(%s::uuid[])
                      AND {vis}
                    UNION ALL
                    SELECT f.id, f.parent_id, f.type, f.kind, f.status, f.flags, f.title,
                           f.meta->>'uri' AS uri,
                           lower(f.span) AS span_start,
                           upper(f.span) AS span_end,
                           f.data, f.meta, f.created, f.updated,
                           t.depth + 1 AS depth
                    FROM ONLY fs.files f
                    JOIN tree t ON f.parent_id = t.id
                    WHERE {vis}
                      {depth_clause}
                )
                SELECT id::text AS id, parent_id::text AS parent_id, type, kind, status, flags,
                       title, uri, span_start, span_end, data, meta, created, updated, depth
                FROM tree
                ORDER BY depth ASC, lower(coalesce(title, '')) ASC, id ASC
                """,
                tuple(params),
            )
            return [dict(r) for r in cur.fetchall()]

    def get_instances(self, file_id: str) -> list[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT i.id::text AS id,
                       i.parent_id::text AS parent_id,
                       i.type,
                       i.kind,
                       i.status,
                       i.flags,
                       i.title,
                       i.meta->>'source' AS source,
                       i.meta->>'source_key' AS source_key,
                       i.meta->>'uri' AS uri,
                       i.meta->>'host' AS host,
                       i.data,
                       i.meta,
                       i.created,
                       i.updated
                FROM ONLY fs.instances i
                WHERE i.parent_id = %s::uuid
                  AND i.status IS DISTINCT FROM 'rejected'
                  AND (coalesce(i.flags, 0) & 4) = 0
                ORDER BY i.meta->>'source' ASC, i.meta->>'uri' ASC
                """,
                (file_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def search_files(
        self,
        query: str,
        *,
        under_uri: str | None = None,
        in_archive: bool | None = None,
        ld_type: str | None = None,
        limit: int = 100,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        conds = [self._vis("f", include_hidden)]
        params: list[Any] = []
        term = query.strip()
        if term:
            like = f"%{term}%"
            conds.append(
                "(coalesce(f.title, '') ILIKE %s OR coalesce(f.meta->>'uri', '') ILIKE %s "
                "OR coalesce(f.data->>'member_path', '') ILIKE %s)"
            )
            params.extend([like, like, like])
        if under_uri:
            clean = under_uri.rstrip("/")
            conds.append("(f.meta->>'uri' = %s OR f.meta->>'uri' LIKE %s)")
            params.extend([clean, clean + "/%"])
        if in_archive is True:
            conds.append("coalesce((f.data->>'is_archive_member')::boolean, false)")
        elif in_archive is False:
            conds.append("NOT coalesce((f.data->>'is_archive_member')::boolean, false)")
        if ld_type:
            conds.append("f.type = %s")
            params.append(ld_type)
        params.append(max(1, int(limit)))
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT f.id::text AS id,
                       f.parent_id::text AS parent_id,
                       f.type,
                       f.kind,
                       f.status,
                       f.flags,
                       f.title,
                       f.meta->>'uri' AS uri,
                       lower(f.span) AS span_start,
                       upper(f.span) AS span_end,
                       f.data,
                       f.meta,
                       f.created,
                       f.updated
                FROM ONLY fs.files f
                WHERE {' AND '.join(conds)}
                ORDER BY lower(coalesce(f.title, '')) ASC, f.meta->>'uri' ASC
                LIMIT %s
                """,
                tuple(params),
            )
            return [dict(r) for r in cur.fetchall()]

    def list_archives(
        self,
        *,
        under_uri: str | None = None,
        scheme: str | None = None,
        indexed_only: bool = False,
        limit: int = 200,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        conds = [
            self._vis("f", include_hidden),
            "(f.type = 'archive' OR coalesce((f.data->>'is_archive')::boolean, false))",
        ]
        params: list[Any] = []
        if under_uri:
            clean = under_uri.rstrip("/")
            conds.append("(f.meta->>'uri' = %s OR f.meta->>'uri' LIKE %s)")
            params.extend([clean, clean + "/%"])
        if scheme:
            conds.append("f.meta->>'uri' LIKE %s")
            params.append(f"{scheme.strip().casefold()}://%")
        if indexed_only:
            conds.append("coalesce((f.data->>'archive_indexed')::boolean, false)")
        params.append(max(1, int(limit)))
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT f.id::text AS id,
                       f.parent_id::text AS parent_id,
                       f.type,
                       f.kind,
                       f.status,
                       f.flags,
                       f.title,
                       f.meta->>'uri' AS uri,
                       lower(f.span) AS span_start,
                       upper(f.span) AS span_end,
                       f.data,
                       f.meta,
                       f.created,
                       f.updated
                FROM ONLY fs.files f
                WHERE {' AND '.join(conds)}
                ORDER BY lower(coalesce(f.title, '')) ASC, f.meta->>'uri' ASC
                LIMIT %s
                """,
                tuple(params),
            )
            return [dict(r) for r in cur.fetchall()]


class D26FileSystem(AbstractFileSystem):
    """Read-only fsspec virtual filesystem backed strictly by Postgres `d26.fs.*`.

    Browse locations, folders, files, and indexed archive contents (including SharePoint/OneDrive
    archives) without calling external services or extracting archives.

    Path forms accepted by `ls`, `info`, `exists`, `isdir`, `isfile`, `find`, `walk`:
    - Virtual hierarchy path: `""`, `"/"`, `"/karelin/SharePoint/AKIBA/Shared Documents/file.zip/sub/a.txt"`
    - Protocol-prefixed virtual path: `"d26://karelin/SharePoint/..."`
    - Direct canonical URI: `"m365://karelin/sharepoint/teams/AKIBA/files/Shared Documents/file.zip/sub/a.txt"`
      or `"file://alex-pc/D:/Dev/CRAP/archive/ttls.zip/a.ttl"`
    """

    protocol = "d26"
    cachable = False

    def __init__(
        self,
        dsn: str | None = None,
        *,
        store: D26FsStore | None = None,
        include_hidden: bool = False,
        show_archives_as_dirs: bool = True,
        offline_only: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if store is not None:
            self.store: D26FsStore = store
        else:
            resolved_dsn = dsn or self._default_dsn()
            self.store = PostgresD26FsStore(resolved_dsn)
        self.include_hidden = bool(include_hidden)
        self.show_archives_as_dirs = bool(show_archives_as_dirs)
        self.offline_only = bool(offline_only)
        self._loc_by_id: dict[str, dict[str, Any]] | None = None
        self._loc_by_path: dict[str, dict[str, Any]] | None = None
        self._loc_by_path_ci: dict[str, str] | None = None
        self._loc_by_uri: dict[str, dict[str, Any]] | None = None
        self._loc_path_by_id: dict[str, str] | None = None
        self._loc_children: dict[str | None, list[dict[str, Any]]] | None = None
        self._synced: dict[str, str] | None = None

    @staticmethod
    def _default_dsn() -> str:
        connections = glob("connections")
        if not isinstance(connections, dict):
            raise KeyError("gppu environment has no 'connections' configuration for d26")
        try:
            dsn = connections["postgres"]["pg"]["databases"]["d26"]["uri"]
        except (KeyError, TypeError) as exc:
            raise KeyError("missing connections.postgres.pg.databases.d26.uri in gppu configuration") from exc
        if not dsn:
            raise ValueError("empty connections.postgres.pg.databases.d26.uri")
        return str(dsn)

    def refresh_locations(self) -> None:
        """Clear cached `fs.locations` hierarchy and `synced_to` links so subsequent calls reload."""
        self._loc_by_id = None
        self._loc_by_path = None
        self._loc_by_path_ci = None
        self._loc_by_uri = None
        self._loc_path_by_id = None
        self._loc_children = None
        self._synced = None

    def _ensure_locations(self) -> None:
        if self._loc_by_id is not None:
            return
        rows = self.store.get_locations(include_hidden=self.include_hidden)
        by_id: dict[str, dict[str, Any]] = {str(r["id"]): r for r in rows}
        children: dict[str | None, list[dict[str, Any]]] = {}
        for r in rows:
            pid = str(r["parent_id"]) if r.get("parent_id") and str(r["parent_id"]) in by_id else None
            children.setdefault(pid, []).append(r)

        # Disambiguate sibling locations sharing a casefolded display name
        name_counts = Counter(
            (str(r["parent_id"]) if r.get("parent_id") in by_id else None, str(r.get("title") or r["id"]).casefold())
            for r in rows
        )

        path_by_id: dict[str, str] = {}
        by_path: dict[str, dict[str, Any]] = {}
        by_path_ci: dict[str, str] = {}
        by_uri: dict[str, dict[str, Any]] = {}

        def _build_path(lid: str, seen: set[str]) -> str:
            if lid in path_by_id:
                return path_by_id[lid]
            if lid in seen:
                return lid
            seen.add(lid)
            rec = by_id[lid]
            pid = str(rec["parent_id"]) if rec.get("parent_id") and str(rec["parent_id"]) in by_id else None
            raw_name = str(rec.get("title") or rec.get("uri") or lid).replace("/", "_")
            seg = raw_name if name_counts[(pid, raw_name.casefold())] == 1 else f"{raw_name} ({lid[:8]})"
            full = f"{_build_path(pid, seen)}/{seg}" if pid else seg
            path_by_id[lid] = full
            by_path[full] = rec
            by_path_ci[full.casefold()] = full
            uri = rec.get("uri")
            if uri:
                by_uri[str(uri).rstrip("/")] = rec
            return full

        for lid in by_id:
            _build_path(lid, set())

        self._loc_by_id = by_id
        self._loc_by_path = by_path
        self._loc_by_path_ci = by_path_ci
        self._loc_by_uri = by_uri
        self._loc_path_by_id = path_by_id
        self._loc_children = children
        self._synced = self.store.get_synced_links()

    @classmethod
    def _strip_protocol(cls, path: str | list[str]) -> Any:
        if isinstance(path, list):
            return [cls._strip_protocol(p) for p in path]
        text = str(path or "").strip()
        if text.startswith("d26://"):
            text = text[len("d26://") :]
        return text

    @staticmethod
    def _is_canonical_uri(path: str) -> bool:
        return "://" in path and not path.startswith("d26://")

    def _entry_from_location(self, loc: dict[str, Any], vpath: str) -> dict[str, Any]:
        data = loc.get("data") or {}
        meta = loc.get("meta") or {}
        synced_to = (self._synced or {}).get(str(loc["id"]))
        entry: dict[str, Any] = {
            "name": vpath,
            "type": "directory",
            "size": 0,
            "id": str(loc["id"]),
            "parent_id": loc.get("parent_id"),
            "ld_type": loc.get("type") or "location",
            "kind": loc.get("kind"),
            "status": loc.get("status"),
            "flags": int(loc.get("flags") or 0),
            "uri": loc.get("uri") or meta.get("uri"),
            "is_location": True,
            "is_archive": False,
            "in_archive": False,
            "web_url": data.get("web_url"),
            "synced_to_id": synced_to,
            "data": data,
            "meta": meta,
        }
        if (mtime := _iso_to_epoch(loc.get("updated"))) is not None:
            entry["mtime"] = mtime
        if (ctime := _iso_to_epoch(loc.get("created"))) is not None:
            entry["ctime"] = ctime
        return entry

    def _entry_from_file(self, row: dict[str, Any], vpath: str) -> dict[str, Any]:
        data = row.get("data") or {}
        meta = row.get("meta") or {}
        is_archive = _is_archive_row(row)
        is_folder = _is_folder_row(row)
        is_dir = is_folder or (is_archive and self.show_archives_as_dirs)
        size = 0 if is_folder else int(data.get("size") or data.get("compressed_bytes") or 0)
        entry: dict[str, Any] = {
            "name": vpath,
            "type": "directory" if is_dir else "file",
            "size": 0 if is_dir else size,
            "archive_size": size if is_archive else None,
            "id": str(row["id"]),
            "parent_id": row.get("parent_id"),
            "ld_type": row.get("type") or "file",
            "kind": row.get("kind"),
            "status": row.get("status"),
            "flags": int(row.get("flags") or 0),
            "uri": row.get("uri") or meta.get("uri"),
            "is_location": False,
            "is_folder": is_folder,
            "is_archive": is_archive,
            "is_container": is_folder or is_archive,
            "in_archive": bool(data.get("in_archive") or data.get("is_archive_member")),
            "archive_uri": data.get("archive_uri"),
            "member_path": data.get("member_path"),
            "archive_format": data.get("archive_format"),
            "archive_indexed": data.get("archive_indexed"),
            "compressed_size": data.get("compressed_size"),
            "members_files": data.get("members_files"),
            "members_folders": data.get("members_folders"),
            "members_bytes": data.get("members_bytes"),
            "web_url": data.get("web_url"),
            "data": data,
            "meta": meta,
        }
        mtime = (
            _iso_to_epoch(data.get("modified_at"))
            or _iso_to_epoch(row.get("span_end"))
            or _iso_to_epoch(row.get("span_start"))
            or _iso_to_epoch(row.get("updated"))
        )
        ctime = (
            _iso_to_epoch(data.get("created_at"))
            or _iso_to_epoch(row.get("span_start"))
            or _iso_to_epoch(row.get("created"))
        )
        if mtime is not None:
            entry["mtime"] = mtime
        if ctime is not None:
            entry["ctime"] = ctime
        return entry

    def _effective_file_parents(self, loc_id: str) -> list[str]:
        """Return location ID plus its `synced_to` target ID (if any) so synced roots list unified files."""
        ids = [loc_id]
        target = (self._synced or {}).get(loc_id)
        if target and target not in ids:
            ids.append(target)
        return ids

    def _direct_file_children(self, parent_ids: list[str]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for pid in parent_ids:
            for row in self.store.get_children(pid, include_hidden=self.include_hidden):
                rid = str(row["id"])
                if rid not in seen:
                    seen.add(rid)
                    out.append(row)
        return out

    def _resolve_target(self, path: str) -> tuple[str, dict[str, Any] | None, str]:
        """Resolve virtual path or canonical URI to `(kind, row, canonical_display_path)`.

        `kind` is `'root'`, `'location'`, or `'file'`. Raises `FileNotFoundError` if missing.
        """
        self._ensure_locations()
        assert self._loc_by_path is not None
        assert self._loc_by_path_ci is not None
        assert self._loc_by_uri is not None
        assert self._loc_path_by_id is not None

        raw = str(path or "").strip()
        if raw.startswith("d26://"):
            raw = raw[len("d26://") :]

        # 1. Direct canonical URI (`m365://...`, `file://...`)
        if self._is_canonical_uri(raw):
            clean_uri = raw.rstrip("/")
            if clean_uri in self._loc_by_uri:
                loc = self._loc_by_uri[clean_uri]
                return "location", loc, clean_uri
            row = self.store.get_file_by_uri(clean_uri)
            if row is not None:
                return "file", row, clean_uri
            # Check if a local synced URI maps onto a remote canonical URI
            for loc_id, target_id in (self._synced or {}).items():
                src_loc = self._loc_by_id.get(loc_id) if self._loc_by_id else None
                dst_loc = self._loc_by_id.get(target_id) if self._loc_by_id else None
                src_uri = (src_loc or {}).get("uri")
                dst_uri = (dst_loc or {}).get("uri")
                if src_uri and dst_uri:
                    su = str(src_uri).rstrip("/")
                    du = str(dst_uri).rstrip("/")
                    if clean_uri.startswith(su + "/"):
                        mapped = du + clean_uri[len(su) :]
                        mapped_row = self.store.get_file_by_uri(mapped)
                        if mapped_row is not None:
                            return "file", mapped_row, clean_uri
            raise FileNotFoundError(raw)

        # 2. Virtual hierarchy path (`""`, `"/"`, `"/karelin/SharePoint/..."`)
        clean = raw.strip("/")
        if not clean:
            return "root", None, ""

        # Exact location path match (case-insensitive)
        if clean.casefold() in self._loc_by_path_ci:
            exact = self._loc_by_path_ci[clean.casefold()]
            return "location", self._loc_by_path[exact], exact

        # Longest matching location prefix, then walk `fs.files` by display_name segment-by-segment
        parts = [p for p in clean.split("/") if p]
        matched_loc: dict[str, Any] | None = None
        matched_prefix = ""
        rest_parts: list[str] = []
        for idx in range(len(parts), 0, -1):
            candidate = "/".join(parts[:idx]).casefold()
            if candidate in self._loc_by_path_ci:
                matched_prefix = self._loc_by_path_ci[candidate]
                matched_loc = self._loc_by_path[matched_prefix]
                rest_parts = parts[idx:]
                break

        if matched_loc is None:
            raise FileNotFoundError(path)

        # Fast path: if location has a canonical URI (or synced_to target URI), try direct URI lookup first
        candidate_uris: list[str] = []
        target_id = (self._synced or {}).get(str(matched_loc["id"]))
        if target_id and self._loc_by_id and target_id in self._loc_by_id:
            t_uri = self._loc_by_id[target_id].get("uri")
            if t_uri:
                candidate_uris.append(f"{str(t_uri).rstrip('/')}/{'/'.join(rest_parts)}")
        if matched_loc.get("uri"):
            candidate_uris.append(f"{str(matched_loc['uri']).rstrip('/')}/{'/'.join(rest_parts)}")
        for cand_uri in candidate_uris:
            hit = self.store.get_file_by_uri(cand_uri)
            if hit is not None:
                return "file", hit, f"{matched_prefix}/{'/'.join(rest_parts)}"

        # Fallback to exact segment walk by parent_id + display_name (handles normalized/aliased titles)
        cur_parent_ids = self._effective_file_parents(str(matched_loc["id"]))
        cur_row: dict[str, Any] | None = None
        resolved_parts = [matched_prefix]
        for seg in rest_parts:
            kids = self._direct_file_children(cur_parent_ids)
            hit = next((k for k in kids if str(k.get("title") or "") == seg), None)
            if hit is None:
                hit = next((k for k in kids if str(k.get("title") or "").casefold() == seg.casefold()), None)
            if hit is None:
                raise FileNotFoundError(path)
            cur_row = hit
            cur_parent_ids = [str(hit["id"])]
            resolved_parts.append(str(hit.get("title") or seg))

        if cur_row is None:
            raise FileNotFoundError(path)
        return "file", cur_row, "/".join(resolved_parts)

    def info(self, path: str = "", **kwargs: Any) -> dict[str, Any]:
        """Return metadata for a root, location, folder, archive, or archive member from `d26.fs.*`."""
        kind, row, display_path = self._resolve_target(path)
        if kind == "root":
            return {"name": "", "type": "directory", "size": 0, "ld_type": "root", "is_location": True}
        if kind == "location":
            assert row is not None
            return self._entry_from_location(row, display_path)
        assert row is not None
        return self._entry_from_file(row, display_path)

    def ls(self, path: str = "", detail: bool = True, **kwargs: Any) -> list[dict[str, Any]] | list[str]:
        """List immediate children of a location, folder, or archive strictly from `d26.fs.*`."""
        kind, row, display_path = self._resolve_target(path)
        use_uri_names = self._is_canonical_uri(display_path)
        rows: list[dict[str, Any]] = []

        if kind == "root":
            assert self._loc_children is not None and self._loc_path_by_id is not None
            for child in self._loc_children.get(None, []):
                rows.append(self._entry_from_location(child, self._loc_path_by_id[str(child["id"])]))
        elif kind == "location":
            assert row is not None and self._loc_children is not None and self._loc_path_by_id is not None
            loc_id = str(row["id"])
            for child_loc in self._loc_children.get(loc_id, []):
                cname = str(child_loc.get("uri") or "") if use_uri_names else self._loc_path_by_id[str(child_loc["id"])]
                rows.append(self._entry_from_location(child_loc, cname))
            for child_file in self._direct_file_children(self._effective_file_parents(loc_id)):
                title = str(child_file.get("title") or child_file["id"])
                cname = (
                    str(child_file.get("uri") or f"{display_path}/{title}")
                    if use_uri_names
                    else f"{display_path}/{title}"
                )
                rows.append(self._entry_from_file(child_file, cname))
        else:
            assert row is not None
            entry = self._entry_from_file(row, display_path)
            if entry["type"] != "directory":
                return [entry] if detail else [entry["name"]]
            for child_file in self.store.get_children(str(row["id"]), include_hidden=self.include_hidden):
                title = str(child_file.get("title") or child_file["id"])
                cname = (
                    str(child_file.get("uri") or f"{display_path}/{title}")
                    if use_uri_names
                    else f"{display_path}/{title}"
                )
                rows.append(self._entry_from_file(child_file, cname))

        return rows if detail else [r["name"] for r in rows]

    def find(
        self,
        path: str = "",
        maxdepth: int | None = None,
        withdirs: bool = False,
        detail: bool = False,
        **kwargs: Any,
    ) -> list[str] | dict[str, dict[str, Any]]:
        """Recursively find entries under a location, folder, or archive using one recursive SQL query."""
        kind, row, display_path = self._resolve_target(path)
        use_uri_names = self._is_canonical_uri(display_path)
        results: dict[str, dict[str, Any]] = {}

        if kind == "file" and row is not None:
            top_entry = self._entry_from_file(row, display_path)
            if top_entry["type"] != "directory":
                return {display_path: top_entry} if detail else [display_path]
            if withdirs:
                results[display_path] = top_entry
            desc = self.store.get_descendants([str(row["id"])], maxdepth=maxdepth, include_hidden=self.include_hidden)
            path_by_id: dict[str, str] = {str(row["id"]): display_path}
            for item in desc:
                pid = str(item["parent_id"])
                parent_p = path_by_id.get(pid, display_path)
                title = str(item.get("title") or item["id"])
                child_p = (
                    str(item.get("uri") or f"{parent_p}/{title}")
                    if use_uri_names
                    else f"{parent_p}/{title}"
                )
                path_by_id[str(item["id"])] = child_p
                entry = self._entry_from_file(item, child_p)
                if withdirs or entry["type"] != "directory":
                    results[child_p] = entry
            return results if detail else list(results.keys())

        # Location or root: recurse cleanly over child locations + single CTE per location's file subtree
        def _collect_loc(loc_row: dict[str, Any], loc_display: str, remaining_depth: int | None) -> None:
            assert self._loc_children is not None and self._loc_path_by_id is not None
            if withdirs:
                results[loc_display] = self._entry_from_location(loc_row, loc_display)
            if remaining_depth is not None and remaining_depth <= 0:
                return
            next_depth = None if remaining_depth is None else remaining_depth - 1
            loc_id = str(loc_row["id"])
            for child_loc in self._loc_children.get(loc_id, []):
                cpath = (
                    str(child_loc.get("uri") or "")
                    if use_uri_names
                    else self._loc_path_by_id[str(child_loc["id"])]
                )
                _collect_loc(child_loc, cpath, next_depth)
            desc = self.store.get_descendants(
                self._effective_file_parents(loc_id),
                maxdepth=remaining_depth,
                include_hidden=self.include_hidden,
            )
            path_by_id: dict[str, str] = {pid: loc_display for pid in self._effective_file_parents(loc_id)}
            for item in desc:
                pid = str(item["parent_id"])
                parent_p = path_by_id.get(pid, loc_display)
                title = str(item.get("title") or item["id"])
                child_p = (
                    str(item.get("uri") or f"{parent_p}/{title}")
                    if use_uri_names
                    else f"{parent_p}/{title}"
                )
                path_by_id[str(item["id"])] = child_p
                entry = self._entry_from_file(item, child_p)
                if withdirs or entry["type"] != "directory":
                    results[child_p] = entry

        if kind == "root":
            assert self._loc_children is not None and self._loc_path_by_id is not None
            if withdirs:
                results[""] = self.info("")
            for top_loc in self._loc_children.get(None, []):
                _collect_loc(top_loc, self._loc_path_by_id[str(top_loc["id"])], maxdepth)
        else:
            assert row is not None
            _collect_loc(row, display_path, maxdepth)

        return results if detail else list(results.keys())

    def search(
        self,
        query: str,
        *,
        under: str | None = None,
        in_archive: bool | None = None,
        ld_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Instant Postgres search across files, folders, and archive members in `d26.fs.files`."""
        under_uri: str | None = None
        if under:
            kind, row, _ = self._resolve_target(under)
            if kind == "location" and row is not None:
                target_id = (self._synced or {}).get(str(row["id"]))
                if target_id and self._loc_by_id and target_id in self._loc_by_id:
                    under_uri = self._loc_by_id[target_id].get("uri") or row.get("uri")
                else:
                    under_uri = row.get("uri")
            elif kind == "file" and row is not None:
                under_uri = row.get("uri")
        rows = self.store.search_files(
            query,
            under_uri=under_uri,
            in_archive=in_archive,
            ld_type=ld_type,
            limit=limit,
            include_hidden=self.include_hidden,
        )
        return [self._entry_from_file(r, str(r.get("uri") or r["id"])) for r in rows]

    def archives(
        self,
        under: str | None = None,
        *,
        scheme: str | None = None,
        indexed_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """List archives stored in `d26.fs.files` without touching disk or remote services."""
        under_uri: str | None = None
        if under:
            kind, row, _ = self._resolve_target(under)
            if row is not None:
                under_uri = row.get("uri")
        rows = self.store.list_archives(
            under_uri=under_uri,
            scheme=scheme,
            indexed_only=indexed_only,
            limit=limit,
            include_hidden=self.include_hidden,
        )
        return [self._entry_from_file(r, str(r.get("uri") or r["id"])) for r in rows]

    def instances(self, path: str) -> list[dict[str, Any]]:
        """Return all `fs.instances` copies recorded for the file/folder/archive at `path`."""
        kind, row, _ = self._resolve_target(path)
        if kind != "file" or row is None:
            return []
        return self.store.get_instances(str(row["id"]))

    def _open(self, path: str, mode: str = "rb", **kwargs: Any) -> BinaryIO:
        """Read-only open. Never calls SharePoint/Graph or hydrates offline placeholders."""
        if mode != "rb":
            raise PermissionError("D26FileSystem is read-only")
        if self.offline_only:
            raise PermissionError(
                f"{path}: D26FileSystem is in offline_only mode (metadata browsing only; no file read or extraction)"
            )
        kind, row, _ = self._resolve_target(path)
        if kind != "file" or row is None:
            raise IsADirectoryError(path)
        data = row.get("data") or {}
        if _is_folder_row(row) or (_is_archive_row(row) and self.show_archives_as_dirs):
            raise IsADirectoryError(path)
        if data.get("is_archive_member"):
            raise PermissionError(
                f"{path}: archive member browsing uses d26.fs metadata only (live extraction is disabled)"
            )
        this_host = socket.gethostname().split(".")[0].casefold()
        for inst in self.store.get_instances(str(row["id"])):
            if inst.get("source") != "local":
                continue
            inst_host = str(inst.get("host") or "").casefold()
            if inst_host and inst_host != this_host:
                continue
            local_path = (inst.get("data") or {}).get("local_path")
            if local_path:
                p = Path(str(local_path))
                if not is_offline_placeholder(p) and os.path.isfile(_win_long_path(p)):
                    return open(_win_long_path(p), "rb")
        raise FileNotFoundError(
            f"{path}: no hydrated local copy on host {this_host!r} (D26FileSystem makes no live cloud service calls)"
        )


register_implementation("d26", D26FileSystem, clobber=True)
