"""Tests for read-only virtual filesystem `D26FileSystem` strictly over `d26.fs.*`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import fsspec
import pytest

from gppu.core import Flags
from gppu.fs.d26fs import D26FileSystem
from gppu.fs.vfs import DesktopFileSystem


class _FakeD26FsStore:
    """In-memory LD 0.4.0 `d26.fs.*` store for deterministic testing with zero Postgres/network calls."""

    def __init__(
        self,
        *,
        locations: list[dict[str, Any]],
        files: list[dict[str, Any]],
        instances: list[dict[str, Any]] | None = None,
        synced_links: dict[str, str] | None = None,
    ) -> None:
        self._locations = locations
        self._files = files
        self._instances = instances or []
        self._synced = synced_links or {}

    @staticmethod
    def _visible(row: dict[str, Any], include_hidden: bool) -> bool:
        if row.get("status") == "rejected":
            return False
        flags = int(row.get("flags") or 0)
        if flags & int(Flags.DELETED):
            return False
        if not include_hidden and (flags & 30):
            return False
        return True

    def get_locations(self, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        return [r for r in self._locations if self._visible(r, include_hidden)]

    def get_synced_links(self) -> dict[str, str]:
        return dict(self._synced)

    def get_file_by_id(self, record_id: str) -> dict[str, Any] | None:
        return next((r for r in self._files if r["id"] == record_id), None)

    def get_file_by_uri(self, uri: str) -> dict[str, Any] | None:
        clean = uri.rstrip("/")
        return next(
            (r for r in self._files if (r.get("uri") or "").rstrip("/") == clean and self._visible(r, True)),
            None,
        )

    def get_children(self, parent_id: str, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        return [r for r in self._files if r.get("parent_id") == parent_id and self._visible(r, include_hidden)]

    def get_descendants(
        self, root_ids: list[str], *, maxdepth: int | None = None, include_hidden: bool = False
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        frontier = list(root_ids)
        depth = 0
        while frontier:
            depth += 1
            if maxdepth is not None and depth > maxdepth:
                break
            nxt: list[str] = []
            for pid in frontier:
                for ch in self.get_children(pid, include_hidden=include_hidden):
                    out.append({**ch, "depth": depth})
                    nxt.append(ch["id"])
            frontier = nxt
        return out

    def get_instances(self, file_id: str) -> list[dict[str, Any]]:
        return [i for i in self._instances if i.get("parent_id") == file_id]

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
        term = query.strip().casefold()
        out = []
        for r in self._files:
            if not self._visible(r, include_hidden):
                continue
            uri = str(r.get("uri") or "")
            data = r.get("data") or {}
            if under_uri and not (uri == under_uri.rstrip("/") or uri.startswith(under_uri.rstrip("/") + "/")):
                continue
            if in_archive is True and not data.get("is_archive_member"):
                continue
            if in_archive is False and data.get("is_archive_member"):
                continue
            if ld_type and r.get("type") != ld_type:
                continue
            hay = f"{r.get('title') or ''} {uri} {data.get('member_path') or ''}".casefold()
            if term and term not in hay:
                continue
            out.append(r)
            if len(out) >= limit:
                break
        return out

    def list_archives(
        self,
        *,
        under_uri: str | None = None,
        scheme: str | None = None,
        indexed_only: bool = False,
        limit: int = 200,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        out = []
        for r in self._files:
            if not self._visible(r, include_hidden):
                continue
            data = r.get("data") or {}
            if r.get("type") != "archive" and not data.get("is_archive"):
                continue
            uri = str(r.get("uri") or "")
            if under_uri and not (uri == under_uri.rstrip("/") or uri.startswith(under_uri.rstrip("/") + "/")):
                continue
            if scheme and not uri.startswith(f"{scheme}://"):
                continue
            if indexed_only and not data.get("archive_indexed"):
                continue
            out.append(r)
            if len(out) >= limit:
                break
        return out


def _sample_store(local_file: Path | None = None) -> _FakeD26FsStore:
    locations = [
        {"id": "1001-host", "parent_id": None, "type": "host", "kind": "host", "status": "active", "flags": 0, "title": "alex-pc", "uri": "file://alex-pc", "data": {}, "meta": {}},
        {"id": "1001-od", "parent_id": "1001-host", "type": "location", "kind": "local_folder", "status": "active", "flags": 0, "title": "OneDrive - Karelin", "uri": "file://alex-pc/D:/OneDrive - Karelin", "data": {}, "meta": {}},
        {"id": "1001-akiba-local", "parent_id": "1001-od", "type": "location", "kind": "local_folder", "status": "active", "flags": 0, "title": "AKIBA", "uri": "file://alex-pc/D:/OneDrive - Karelin/AKIBA", "data": {}, "meta": {}},
        {"id": "1001-tenant", "parent_id": None, "type": "location", "kind": "m365_tenant", "status": "active", "flags": 0, "title": "karelin", "uri": "m365://karelin", "data": {}, "meta": {}},
        {"id": "1001-sp", "parent_id": "1001-tenant", "type": "location", "kind": "m365_site", "status": "active", "flags": 0, "title": "SharePoint", "uri": "m365://karelin/sharepoint", "data": {}, "meta": {}},
        {"id": "1001-akiba-sp", "parent_id": "1001-sp", "type": "drive", "kind": "m365_sharepoint_drive", "status": "active", "flags": 0, "title": "AKIBA", "uri": "m365://karelin/sharepoint/teams/AKIBA/files/Shared Documents", "data": {"web_url": "https://karelin.sharepoint.com/teams/AKIBA/Shared%20Documents"}, "meta": {}},
    ]
    base = "m365://karelin/sharepoint/teams/AKIBA/files/Shared Documents"
    files = [
        {
            "id": "1002-folder",
            "parent_id": "1001-akiba-sp",
            "type": "folder",
            "kind": None,
            "status": "active",
            "flags": 0,
            "title": "Creekview",
            "uri": f"{base}/Creekview",
            "data": {"is_folder": True},
            "meta": {"uri": f"{base}/Creekview"},
        },
        {
            "id": "1002-zip",
            "parent_id": "1002-folder",
            "type": "archive",
            "kind": "zip",
            "status": "parsed",
            "flags": 0,
            "title": "map.zip",
            "uri": f"{base}/Creekview/map.zip",
            "data": {
                "is_folder": False,
                "is_container": True,
                "is_archive": True,
                "archive_format": "zip",
                "archive_indexed": True,
                "size": 14289,
                "members_files": 2,
                "members_folders": 1,
                "members_bytes": 61024,
            },
            "meta": {"uri": f"{base}/Creekview/map.zip"},
        },
        {
            "id": "1002-zip-dir",
            "parent_id": "1002-zip",
            "type": "folder",
            "kind": None,
            "status": "active",
            "flags": int(Flags.RO),
            "title": "layers",
            "uri": f"{base}/Creekview/map.zip/layers",
            "data": {
                "is_folder": True,
                "is_container": True,
                "in_archive": True,
                "is_archive_member": True,
                "archive_uri": f"{base}/Creekview/map.zip",
                "member_path": "layers",
                "archive_format": "zip",
            },
            "meta": {"uri": f"{base}/Creekview/map.zip/layers"},
        },
        {
            "id": "1002-zip-file",
            "parent_id": "1002-zip-dir",
            "type": "file",
            "kind": None,
            "status": "active",
            "flags": int(Flags.RO),
            "title": "grid.shp",
            "uri": f"{base}/Creekview/map.zip/layers/grid.shp",
            "data": {
                "is_folder": False,
                "is_container": False,
                "in_archive": True,
                "is_archive_member": True,
                "archive_uri": f"{base}/Creekview/map.zip",
                "member_path": "layers/grid.shp",
                "archive_format": "zip",
                "size": 40960,
                "compressed_size": 8192,
                "modified_at": "2025-05-01T12:00:00+00:00",
            },
            "meta": {"uri": f"{base}/Creekview/map.zip/layers/grid.shp"},
        },
        {
            "id": "1002-note",
            "parent_id": "1002-folder",
            "type": "file",
            "kind": None,
            "status": "active",
            "flags": 0,
            "title": "readme.md",
            "uri": f"{base}/Creekview/readme.md",
            "data": {"is_folder": False, "size": 12},
            "meta": {"uri": f"{base}/Creekview/readme.md"},
        },
        {
            "id": "1002-rejected",
            "parent_id": "1002-folder",
            "type": "file",
            "kind": None,
            "status": "rejected",
            "flags": int(Flags.DELETED),
            "title": "secret.tmp",
            "uri": f"{base}/Creekview/secret.tmp",
            "data": {"is_folder": False, "size": 5},
            "meta": {"uri": f"{base}/Creekview/secret.tmp"},
        },
    ]
    instances = []
    if local_file is not None:
        instances.append(
            {
                "id": "100a-local",
                "parent_id": "1002-note",
                "type": "instance",
                "kind": "local",
                "status": "active",
                "flags": 0,
                "source": "local",
                "host": "",
                "data": {"local_path": str(local_file)},
                "meta": {"source": "local"},
            }
        )
    return _FakeD26FsStore(
        locations=locations,
        files=files,
        instances=instances,
        synced_links={"1001-akiba-local": "1001-akiba-sp"},
    )


def test_d26fs_browses_sharepoint_archives_by_virtual_path_and_uri_without_service_calls():
    store = _sample_store()
    fs = fsspec.filesystem("d26", store=store)
    assert isinstance(fs, D26FileSystem)

    # Top-level locations
    roots = fs.ls("", detail=False)
    assert set(roots) == {"alex-pc", "karelin"}

    # Browse SharePoint archive as a directory via virtual path
    zip_vpath = "karelin/SharePoint/AKIBA/Creekview/map.zip"
    assert fs.isdir(zip_vpath) is True
    zip_info = fs.info(zip_vpath)
    assert zip_info["is_archive"] is True
    assert zip_info["archive_format"] == "zip"
    assert zip_info["members_files"] == 2

    inside = fs.ls(zip_vpath, detail=True)
    assert len(inside) == 1
    assert inside[0]["name"] == f"{zip_vpath}/layers"
    assert inside[0]["type"] == "directory"
    assert inside[0]["in_archive"] is True

    leaf = fs.ls(f"{zip_vpath}/layers", detail=True)
    assert len(leaf) == 1
    assert leaf[0]["name"] == f"{zip_vpath}/layers/grid.shp"
    assert leaf[0]["type"] == "file"
    assert leaf[0]["size"] == 40960
    assert leaf[0]["compressed_size"] == 8192

    # Direct canonical m365:// URI addressing works identically
    m365_zip = "m365://karelin/sharepoint/teams/AKIBA/files/Shared Documents/Creekview/map.zip"
    assert fs.ls(m365_zip, detail=False) == [f"{m365_zip}/layers"]
    assert fs.info(f"{m365_zip}/layers/grid.shp")["size"] == 40960

    # Synced local location follows synced_to link transparently into SharePoint archive
    synced_entries = fs.ls("alex-pc/OneDrive - Karelin/AKIBA/Creekview/map.zip/layers", detail=False)
    assert synced_entries == ["alex-pc/OneDrive - Karelin/AKIBA/Creekview/map.zip/layers/grid.shp"]

    # Rejected records stay hidden
    assert fs.exists("karelin/SharePoint/AKIBA/Creekview/secret.tmp") is False


def test_d26fs_find_search_archives_readonly_and_desktop_vfs(tmp_path: Path):
    note = tmp_path / "readme.md"
    note.write_bytes(b"hello local\n")
    store = _sample_store(local_file=note)
    fs = D26FileSystem(store=store)

    # Recursive find into SharePoint archive
    found = fs.find("karelin/SharePoint/AKIBA/Creekview", withdirs=False)
    assert "karelin/SharePoint/AKIBA/Creekview/map.zip/layers/grid.shp" in found
    assert "karelin/SharePoint/AKIBA/Creekview/readme.md" in found

    # Search strictly inside archives
    hits = fs.search("grid", in_archive=True)
    assert len(hits) == 1
    assert hits[0]["member_path"] == "layers/grid.shp"

    # Archives catalog
    archs = fs.archives(scheme="m365", indexed_only=True)
    assert len(archs) == 1
    assert archs[0]["archive_format"] == "zip"

    # Read-only and zero live extraction guarantees
    with pytest.raises(PermissionError):
        fs.open("karelin/SharePoint/AKIBA/Creekview/readme.md", "wb")
    with pytest.raises(PermissionError):
        fs.open("karelin/SharePoint/AKIBA/Creekview/map.zip/layers/grid.shp", "rb")

    # Local hydrated file open succeeds when offline_only=False, blocked when offline_only=True
    with fs.open("karelin/SharePoint/AKIBA/Creekview/readme.md", "rb") as fh:
        assert fh.read() == b"hello local\n"
    offline_fs = D26FileSystem(store=store, offline_only=True)
    with pytest.raises(PermissionError):
        offline_fs.open("karelin/SharePoint/AKIBA/Creekview/readme.md", "rb")

    # DesktopFileSystem integration (FUSE/WinFsp mount layer)
    desktop = DesktopFileSystem({"d26": fs})
    listed = desktop.ls("/d26/karelin/SharePoint/AKIBA/Creekview/map.zip/layers", detail=False)
    assert listed == ["/d26/karelin/SharePoint/AKIBA/Creekview/map.zip/layers/grid.shp"]
