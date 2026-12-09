"""gppu.fs.catalog: unified LD 0.4.0 `/ld/v1/fs` CatalogFileSystem, local synced-folder enrichment in GppuFileSystem,
and catalog helper unit tests."""

from __future__ import annotations

import json
import socket
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

pytest.importorskip('fastapi')
import fsspec
from fastapi import FastAPI, HTTPException, Query
from fastapi.testclient import TestClient

from gppu.core import Flags
from gppu.fs.catalog import (
    DEFAULT_CATALOG_URL,
    CatalogFileSystem,
    _normalize_fs_api_url,
    _text,
    api,
    label,
    paths,
    where,
)
from gppu.fs.catalog import catalog as locations
from gppu.fs.gppufs import GppuFileSystem
from gppu.fs.vfs import DesktopFileSystem

LIBRARY, ROOT, FOLDER, FILE = (UUID(f'00000000-0000-0000-0000-00000000000{n}') for n in range(1, 5))


class Held:
    """In-memory catalog double for `api()` helper tests."""

    def locations(self):
        return [
            {'id': 'tenant', 'name': 'Karelin', 'canonical': 'm365://karelin', 'parent': None, 'indexed': False},
            {'id': 'library', 'name': 'Statements', 'canonical': 'm365://karelin/sharepoint/Statements', 'parent': 'tenant', 'indexed': True},
            {'id': 'one', 'name': 'github', 'canonical': None, 'parent': None, 'indexed': False},
            {'id': 'two', 'name': 'github', 'canonical': None, 'parent': None, 'indexed': True},
        ]

    def columns(self):
        return ['ContentType', '_StartDate', 'TaxYear']

    def entries(self, location=None, parent=None, path=None):
        if path == 'Karelin/Statements/Statements':
            return iter([
                {
                    'id': FILE, 'kind': 'file', 'name': '2019 Statements.pdf', 'size': 100,
                    'files': None, 'folders': None, 'modified': '2026-05-30T00:00:00+00:00',
                    'created': '2026-05-04T00:00:00Z', 'content_type': 'Statement',
                    'columns': {'ContentType': 'Statement', '_StartDate': '2019-01-01'},
                },
                {
                    'id': FOLDER, 'kind': 'folder', 'name': 'Tax Forms', 'size': 200,
                    'files': 1, 'folders': 0, 'modified': None, 'created': None,
                    'content_type': 'Folder', 'columns': {'ContentType': 'Folder'},
                },
            ])
        return iter([])


def _build_ld_fs_app(
    *,
    local_sync_root: Path | None = None,
    host: str = 'alex-pc',
    prefix: str = '/ld/v1/fs',
) -> tuple[FastAPI, dict[str, int]]:
    """In-memory FastAPI app mirroring `CRAP/ld/api/fs.py` (`/ld/v1/fs/*` or `/api/fs/*`)."""
    local_root_posix = (local_sync_root.as_posix().rstrip('/')) if local_sync_root else 'D:/OneDrive - Karelin/AKIBA'
    base = 'm365://karelin/sharepoint/teams/AKIBA/files/Shared Documents'
    calls = {'locations': 0, 'browse': 0, 'search': 0, 'archives': 0, 'links': 0}

    locs = [
        {'id': '1001-host', 'parent_id': None, 'type': 'host', 'kind': 'host', 'status': 'active', 'flags': 0,
         'display_name': host, 'uri': f'file://{host}', 'host': host, 'data': {}, 'meta': {}},
        {'id': '1001-od', 'parent_id': '1001-host', 'type': 'location', 'kind': 'local_folder', 'status': 'active', 'flags': 0,
         'display_name': 'OneDrive - Karelin', 'uri': f'file://{host}/D:/OneDrive - Karelin', 'host': host, 'data': {}, 'meta': {}},
        {'id': '1001-akiba-local', 'parent_id': '1001-od', 'type': 'location', 'kind': 'local_folder', 'status': 'active', 'flags': 0,
         'display_name': 'AKIBA', 'uri': f'file://{host}/{local_root_posix.lstrip("/")}',
         'local_path': local_root_posix, 'host': host, 'data': {}, 'meta': {}},
        {'id': '1001-tenant', 'parent_id': None, 'type': 'location', 'kind': 'm365_tenant', 'status': 'active', 'flags': 0,
         'display_name': 'karelin', 'uri': 'm365://karelin', 'tenant': 'karelin', 'data': {}, 'meta': {}},
        {'id': '1001-sp', 'parent_id': '1001-tenant', 'type': 'location', 'kind': 'm365_site', 'status': 'active', 'flags': 0,
         'display_name': 'SharePoint', 'uri': 'm365://karelin/sharepoint', 'tenant': 'karelin', 'data': {}, 'meta': {}},
        {'id': '1001-akiba-sp', 'parent_id': '1001-sp', 'type': 'drive', 'kind': 'm365_sharepoint_drive', 'status': 'active', 'flags': 0,
         'display_name': 'AKIBA', 'uri': base, 'tenant': 'karelin', 'drive_id': 'drv-akiba',
         'web_url': 'https://karelin.sharepoint.com/teams/AKIBA/Shared%20Documents', 'data': {}, 'meta': {}},
        {'id': '10010101-a255-8bdd-be5b-8a2d5fb8cb8d', 'parent_id': None, 'type': 'location', 'kind': 'git', 'status': 'active', 'flags': 0,
         'display_name': 'github', 'uri': 'git://github/a', 'data': {}, 'meta': {}},
        {'id': '10010101-a255-8bdd-be5f-425892c55395', 'parent_id': None, 'type': 'location', 'kind': 'git', 'status': 'active', 'flags': 0,
         'display_name': 'github', 'uri': 'git://github/b', 'data': {}, 'meta': {}},
        {'id': '10010101-a256-80fa-a809-7143e10ba900', 'parent_id': None, 'type': 'location', 'kind': 'obsidian_vault', 'status': 'active', 'flags': 0,
         'display_name': 'Obsidian', 'uri': 'obsidian://_', 'host': host, 'local_path': 'D:/_', 'data': {}, 'meta': {}},
        {'id': '10010101-a256-80fa-a809-ab53fdd6a4ac', 'parent_id': '1001-host', 'type': 'location', 'kind': 'local_folder', 'status': 'active', 'flags': 0,
         'display_name': 'Obsidian (_)', 'uri': f'file://{host}/D:/_', 'host': host, 'local_path': 'D:/_', 'data': {}, 'meta': {}},
    ]
    synced = {
        '1001-akiba-local': ('1001-akiba-sp', base),
        '10010101-a256-80fa-a809-ab53fdd6a4ac': ('10010101-a256-80fa-a809-7143e10ba900', 'obsidian://_'),
    }

    files = [
        {
            'id': '1002-folder', 'parent_id': '1001-akiba-sp', 'type': 'folder', 'kind': None, 'status': 'active', 'flags': 0,
            'display_name': 'Creekview', 'uri': f'{base}/Creekview', 'is_location': False, 'is_folder': True,
            'is_archive': False, 'is_container': True, 'in_archive': False, 'is_archive_member': False,
            'm365_tenant': 'karelin', 'm365_drive_id': 'drv-akiba',
            'web_url': 'https://karelin.sharepoint.com/teams/AKIBA/Shared%20Documents/Creekview',
        },
        {
            'id': '1002-zip', 'parent_id': '1002-folder', 'type': 'archive', 'kind': 'zip', 'status': 'parsed', 'flags': 0,
            'display_name': 'map.zip', 'uri': f'{base}/Creekview/map.zip', 'is_location': False, 'is_folder': False,
            'is_archive': True, 'is_container': True, 'in_archive': False, 'is_archive_member': False,
            'archive_format': 'zip', 'archive_indexed': True, 'size': 14289,
            'members_files': 2, 'members_folders': 1, 'members_bytes': 61024,
            'm365_tenant': 'karelin', 'm365_drive_id': 'drv-akiba',
            'web_url': 'https://karelin.sharepoint.com/teams/AKIBA/Shared%20Documents/Creekview/map.zip',
        },
        {
            'id': '1002-zip-dir', 'parent_id': '1002-zip', 'type': 'folder', 'kind': None, 'status': 'active',
            'flags': int(Flags.RO), 'display_name': 'layers', 'uri': f'{base}/Creekview/map.zip/layers',
            'is_location': False, 'is_folder': True, 'is_archive': False, 'is_container': True,
            'in_archive': True, 'is_archive_member': True, 'archive_uri': f'{base}/Creekview/map.zip',
            'member_path': 'layers', 'archive_format': 'zip',
        },
        {
            'id': '1002-zip-file', 'parent_id': '1002-zip-dir', 'type': 'file', 'kind': None, 'status': 'active',
            'flags': int(Flags.RO), 'display_name': 'grid.shp', 'uri': f'{base}/Creekview/map.zip/layers/grid.shp',
            'is_location': False, 'is_folder': False, 'is_archive': False, 'is_container': False,
            'in_archive': True, 'is_archive_member': True, 'archive_uri': f'{base}/Creekview/map.zip',
            'member_path': 'layers/grid.shp', 'archive_format': 'zip', 'size': 40960, 'compressed_size': 8192,
            'modified_at': '2025-05-01T12:00:00+00:00',
        },
        {
            'id': '1002-note', 'parent_id': '1002-folder', 'type': 'markdown', 'kind': None, 'status': 'active', 'flags': 0,
            'display_name': 'readme.md', 'uri': f'{base}/Creekview/readme.md', 'is_location': False, 'is_folder': False,
            'is_archive': False, 'is_container': False, 'in_archive': False, 'is_archive_member': False,
            'size': 12, 'm365_tenant': 'karelin', 'm365_drive_id': 'drv-akiba',
            'doc_title': 'Creekview Readme', 'tags': ['sharepoint', 'akiba'],
            'web_url': 'https://karelin.sharepoint.com/teams/AKIBA/Shared%20Documents/Creekview/readme.md',
            'modified_at': '2026-05-30T00:00:00+00:00',
        },
        {
            'id': '1002-rejected', 'parent_id': '1002-folder', 'type': 'file', 'kind': None, 'status': 'rejected',
            'flags': int(Flags.DELETED), 'display_name': 'secret.tmp', 'uri': f'{base}/Creekview/secret.tmp',
            'is_location': False, 'is_folder': False, 'is_archive': False, 'is_container': False,
            'in_archive': False, 'is_archive_member': False, 'size': 5,
        },
    ]

    def _vis(row: dict[str, Any], show_hidden: bool) -> bool:
        if row.get('status') == 'rejected' or (int(row.get('flags') or 0) & int(Flags.DELETED)):
            return False
        if not show_hidden and (int(row.get('flags') or 0) & 30):
            return False
        return True

    def _loc_item(loc: dict[str, Any]) -> dict[str, Any]:
        sid, suri = synced.get(loc['id'], (None, None))
        return {
            **loc, 'is_location': True, 'is_folder': False, 'is_archive': False, 'is_container': True,
            'in_archive': False, 'is_archive_member': False, 'synced_to_id': sid, 'synced_to_uri': suri,
        }

    app = FastAPI()

    @app.get(f'{prefix}/locations')
    def fs_locations():
        calls['locations'] += 1
        visible = [l for l in locs if _vis(l, False)]
        return {'total': len(visible), 'items': visible}

    @app.get(f'{prefix}/browse')
    def fs_browse(
        node_id: str | None = None,
        uri: str | None = None,
        show_hidden: bool = False,
        limit: int = Query(200, ge=1, le=1000),
        offset: int = Query(0, ge=0),
    ):
        calls['browse'] += 1
        node = None
        is_loc = False
        if node_id:
            loc = next((l for l in locs if l['id'] == node_id and _vis(l, show_hidden)), None)
            if loc:
                node, is_loc = _loc_item(loc), True
            else:
                f = next((x for x in files if x['id'] == node_id and _vis(x, show_hidden)), None)
                if f:
                    node, is_loc = dict(f), False
                else:
                    raise HTTPException(404, f'not found: {node_id}')
        elif uri:
            clean = uri.rstrip('/')
            loc = next((l for l in locs if (l.get('uri') or '').rstrip('/') == clean and _vis(l, show_hidden)), None)
            if loc:
                node, is_loc = _loc_item(loc), True
            else:
                f = next((x for x in files if (x.get('uri') or '').rstrip('/') == clean and _vis(x, show_hidden)), None)
                if f:
                    node, is_loc = dict(f), False
                else:
                    raise HTTPException(404, f'not found: {clean}')

        items: list[dict[str, Any]] = []
        if node is None:
            items = [_loc_item(l) for l in locs if l['parent_id'] is None and _vis(l, show_hidden)]
        elif is_loc:
            items.extend(_loc_item(l) for l in locs if l['parent_id'] == node['id'] and _vis(l, show_hidden))
            pids = [node['id']]
            if node.get('synced_to_id'):
                pids.append(node['synced_to_id'])
            items.extend(dict(f) for f in files if f['parent_id'] in pids and _vis(f, show_hidden))
        else:
            items.extend(dict(f) for f in files if f['parent_id'] == node['id'] and _vis(f, show_hidden))

        return {'node': node, 'breadcrumbs': [], 'total': len(items), 'limit': limit, 'offset': offset, 'items': items[offset:offset + limit]}

    @app.get(f'{prefix}/search')
    def fs_search(q: str, in_archive: bool | None = None, scheme: str | None = None, type: str | None = None, limit: int = 100):
        calls['search'] += 1
        term = q.strip().casefold()
        out = []
        for f in files:
            if not _vis(f, False):
                continue
            if in_archive is True and not f.get('is_archive_member'):
                continue
            if in_archive is False and f.get('is_archive_member'):
                continue
            if scheme and not (f.get('uri') or '').startswith(f'{scheme}://'):
                continue
            if type and f.get('type') != type:
                continue
            hay = f"{f['display_name']} {f.get('uri') or ''} {f.get('member_path') or ''}".casefold()
            if term in hay:
                out.append(dict(f))
        return {'total': len(out), 'items': out[:limit]}

    @app.get(f'{prefix}/archives')
    def fs_archives(source: str = 'all', archive_format: str | None = None, indexed: str = 'all', limit: int = 200):
        calls['archives'] += 1
        out = []
        for f in files:
            if not _vis(f, False) or not f.get('is_archive'):
                continue
            if source == 'm365' and not (f.get('uri') or '').startswith('m365://'):
                continue
            if source == 'local' and not (f.get('uri') or '').startswith('file://'):
                continue
            if archive_format and f.get('archive_format') != archive_format:
                continue
            if indexed == 'yes' and not f.get('archive_indexed'):
                continue
            out.append(dict(f))
        return {'total': len(out), 'items': out[:limit]}

    @app.get(f'{prefix}/links')
    def fs_links(id: str):
        calls['links'] += 1
        if id == '1001-akiba-local':
            return {'id': id, 'total': 1, 'items': [{'id': '1010-sync', 'type': 'synced_to', 'from_id': '1001-akiba-local', 'to_id': '1001-akiba-sp'}]}
        return {'id': id, 'total': 0, 'items': []}

    return app, calls


def test_normalize_fs_api_url_handles_ld_v1_and_d26():
    assert DEFAULT_CATALOG_URL == 'https://api.karel.in/ld/v1/fs'
    assert _normalize_fs_api_url('https://api.karel.in/ld/v1/fs') == ('https://api.karel.in', '/ld/v1/fs')
    assert _normalize_fs_api_url('https://api.karel.in/ld/v1') == ('https://api.karel.in', '/ld/v1/fs')
    assert _normalize_fs_api_url('https://api.karel.in') == ('https://api.karel.in', '/ld/v1/fs')
    assert _normalize_fs_api_url('https://d26.karel.in') == ('https://d26.karel.in', '/api/fs')
    assert _normalize_fs_api_url('http://testserver/ld/v1/fs') == ('http://testserver', '/ld/v1/fs')
    assert _normalize_fs_api_url('http://testserver/api/fs') == ('http://testserver', '/api/fs')
    assert _normalize_fs_api_url('http://testserver') == ('http://testserver', '/api/fs')


def test_catalog_browses_sharepoint_archives_synced_to_and_uris_without_service_calls(tmp_path: Path):
    app, _ = _build_ld_fs_app(prefix='/ld/v1/fs')
    fs = CatalogFileSystem('https://api.karel.in/ld/v1/fs', client=TestClient(app), host='alex-pc', cache_dir=tmp_path / 'cache')

    # Root locations & ShardUUIDv8 sibling disambiguation (shared `10010101` prefix MUST NOT collide!)
    roots = fs.ls('', detail=False)
    assert set(roots) == {'alex-pc', 'karelin', 'Obsidian', 'github (5fb8cb8d)', 'github (92c55395)'}
    assert len(roots) == 5
    assert fs.info('karelin')['type'] == 'directory'
    assert fs.info('github (5fb8cb8d)')['uri'] == 'git://github/a'
    assert fs.info('github (92c55395)')['uri'] == 'git://github/b'

    # Location info() populates synced_to_id & synced_to_uri even when /locations omits them
    akiba_info = fs.info('alex-pc/OneDrive - Karelin/AKIBA')
    assert akiba_info['synced_to_id'] == '1001-akiba-sp'
    assert akiba_info['synced_to_uri'] == 'm365://karelin/sharepoint/teams/AKIBA/files/Shared Documents'

    # Dual locations sharing local_path (e.g. Obsidian vault + local folder at D:/_) resolve synced_to cleanly
    assert fs.resolve_synced_uri(r'D:\_') == ('D:/_', '', 'obsidian://_')
    assert fs.resolve_synced_uri(r'D:\_\Projects\note.md') == ('D:/_', 'Projects/note.md', 'obsidian://_/Projects/note.md')

    # Percent-encoded & Windows case-variant canonical URIs resolve cleanly
    assert fs.info('m365://karelin/sharepoint/teams/AKIBA/files/Shared%20Documents/Creekview/readme.md')['id'] == '1002-note'
    assert fs.info('file://alex-pc/D:/OneDrive%20-%20Karelin/AKIBA/Creekview/readme.md')['id'] == '1002-note'
    assert fs.info('file://alex-pc/d:/onedrive - karelin/akiba')['id'] == '1001-akiba-local'

    # Browse SharePoint archive as a directory via virtual path
    zip_vpath = 'karelin/SharePoint/AKIBA/Creekview/map.zip'
    assert fs.isdir(zip_vpath) is True
    zip_info = fs.info(zip_vpath)
    assert zip_info['is_archive'] is True
    assert zip_info['archive_format'] == 'zip'
    assert zip_info['members_files'] == 2

    inside = fs.ls(zip_vpath, detail=True)
    assert len(inside) == 1
    assert inside[0]['name'] == f'{zip_vpath}/layers'
    assert inside[0]['type'] == 'directory'
    assert inside[0]['in_archive'] is True

    leaf = fs.ls(f'{zip_vpath}/layers', detail=True)
    assert len(leaf) == 1
    assert leaf[0]['name'] == f'{zip_vpath}/layers/grid.shp'
    assert leaf[0]['type'] == 'file'
    assert leaf[0]['size'] == 40960
    assert leaf[0]['compressed_size'] == 8192

    # Direct canonical m365:// URI addressing works identically
    m365_zip = 'm365://karelin/sharepoint/teams/AKIBA/files/Shared Documents/Creekview/map.zip'
    assert fs.ls(m365_zip, detail=False) == [f'{m365_zip}/layers']
    assert fs.info(f'{m365_zip}/layers/grid.shp')['size'] == 40960

    # Synced local location follows synced_to link transparently into SharePoint archive
    synced_entries = fs.ls('alex-pc/OneDrive - Karelin/AKIBA/Creekview/map.zip/layers', detail=False)
    assert synced_entries == ['alex-pc/OneDrive - Karelin/AKIBA/Creekview/map.zip/layers/grid.shp']

    # Rejected records stay hidden
    assert fs.exists('karelin/SharePoint/AKIBA/Creekview/secret.tmp') is False
    with pytest.raises(FileNotFoundError):
        fs.ls('Nowhere')


def test_catalog_find_search_archives_links_readonly_and_desktop_vfs(tmp_path: Path):
    sync_root = tmp_path / 'AKIBA'
    (sync_root / 'Creekview').mkdir(parents=True)
    note = sync_root / 'Creekview' / 'readme.md'
    note.write_bytes(b'hello local\n')

    app, _ = _build_ld_fs_app(local_sync_root=sync_root, host='alex-pc', prefix='/ld/v1/fs')
    tc = TestClient(app)
    fs = CatalogFileSystem('https://api.karel.in/ld/v1/fs', client=tc, host='alex-pc', cache_dir=tmp_path / 'cache')

    # Recursive find into SharePoint archive
    found = fs.find('karelin/SharePoint/AKIBA/Creekview', withdirs=False)
    assert 'karelin/SharePoint/AKIBA/Creekview/map.zip/layers/grid.shp' in found
    assert 'karelin/SharePoint/AKIBA/Creekview/readme.md' in found

    # Search strictly inside archives
    hits = fs.search('grid', in_archive=True)
    assert len(hits) == 1
    assert hits[0]['member_path'] == 'layers/grid.shp'

    # Archives catalog
    archs = fs.archives(scheme='m365', indexed_only=True)
    assert len(archs) == 1
    assert archs[0]['archive_format'] == 'zip'

    # Links endpoint
    links = fs.links('alex-pc/OneDrive - Karelin/AKIBA')
    assert len(links) == 1 and links[0]['type'] == 'synced_to'

    # Read-only and zero live extraction guarantees
    with pytest.raises(PermissionError):
        fs.open('karelin/SharePoint/AKIBA/Creekview/readme.md', 'wb')
    with pytest.raises(PermissionError):
        fs.open('karelin/SharePoint/AKIBA/Creekview/map.zip/layers/grid.shp', 'rb')

    # Local hydrated copy opens cleanly when offline_only=False; blocked when offline_only=True
    with fs.open('karelin/SharePoint/AKIBA/Creekview/readme.md', 'rb') as fh:
        assert fh.read() == b'hello local\n'
    offline_fs = CatalogFileSystem('https://api.karel.in/ld/v1/fs', client=tc, host='alex-pc', offline_only=True, cache_dir=tmp_path / 'cache')
    with pytest.raises(PermissionError):
        offline_fs.open('karelin/SharePoint/AKIBA/Creekview/readme.md', 'rb')

    # DesktopFileSystem integration (FUSE/WinFsp mount layer)
    desktop = DesktopFileSystem({'Catalog': fs})
    listed = desktop.ls('/Catalog/karelin/SharePoint/AKIBA/Creekview/map.zip/layers', detail=False)
    assert listed == ['/Catalog/karelin/SharePoint/AKIBA/Creekview/map.zip/layers/grid.shp']


def test_gppufs_enriches_synced_local_folder_in_memory_and_cache_without_mutating_sidecar(tmp_path: Path):
    """Browsing a synced local folder through `GppuFileSystem(catalog=...)` enriches entries on the fly
    with SharePoint metadata (cached in memory + ephemeral cache dir) while leaving `.gppufs.sqlite`
    on disk bit-for-bit untouched (including legacy `0x1003` and `user_version=0` NULL IDs)."""
    sync_root = tmp_path / 'AKIBA'
    creekview = sync_root / 'Creekview'
    creekview.mkdir(parents=True)
    (creekview / 'readme.md').write_text('# Creekview local\n', encoding='utf-8')
    (creekview / 'map.zip').write_bytes(b'PK\x05\x06' + b'\x00' * 18)

    # First index locally without catalog, then stamp legacy 0x1003 / user_version=0 on sidecar
    base_fs = GppuFileSystem()
    base_fs.ls(creekview)
    sidecar = creekview / '.Creekview.gppufs.sqlite'
    legacy_id = '10030100-0000-0000-01a1-8b291f9af6c9'
    with closing(sqlite3.connect(sidecar)) as db, db:
        db.execute("UPDATE gppufs_entries SET metadata=json_set(metadata, '$.gppu.id', ?) WHERE path='readme.md'", (legacy_id,))
        db.execute("UPDATE gppufs_entries SET metadata=json_remove(metadata, '$.gppu.id') WHERE path='map.zip'")
        db.execute('PRAGMA user_version = 0')
    before_bytes = sidecar.read_bytes()
    before_mtime_ns = sidecar.stat().st_mtime_ns

    GppuFileSystem.clear_instance_cache()
    import gppu.fs.gppufs
    gppu.fs.gppufs._INDEXES.clear()

    host = socket.gethostname().split('.')[0].casefold()
    cache_dir = tmp_path / 'ephemeral_cache'
    app, calls = _build_ld_fs_app(local_sync_root=sync_root, host=host, prefix='/ld/v1/fs')
    cat = CatalogFileSystem('https://api.karel.in/ld/v1/fs', client=TestClient(app), host=host, cache_dir=cache_dir)
    fs = GppuFileSystem(catalog=cat)

    # Local synced listing gets SharePoint enrichment in memory
    rows = {Path(r['name']).name: r for r in fs.ls(creekview)}
    readme = rows['readme.md']
    assert readme['gppu']['id'] == legacy_id
    assert readme['gppu']['catalog']['m365_tenant'] == 'karelin'
    assert readme['gppu']['catalog']['doc_title'] == 'Creekview Readme'
    assert readme['web_url'] == 'https://karelin.sharepoint.com/teams/AKIBA/Shared%20Documents/Creekview/readme.md'
    assert rows['map.zip']['gppu'].get('id') is None
    assert rows['map.zip']['gppu']['catalog']['members_files'] == 2

    # Ephemeral cache file was populated, and second ls hits memory cache without another /browse call
    assert list(cache_dir.glob('*.json'))
    browse_count = calls['browse']
    info_row = fs.info(creekview / 'readme.md')
    assert info_row['gppu']['catalog']['doc_title'] == 'Creekview Readme'
    assert calls['browse'] == browse_count

    # Sidecar .gppufs.sqlite on disk was NEVER modified and contains ZERO SharePoint metadata
    assert sidecar.read_bytes() == before_bytes
    assert sidecar.stat().st_mtime_ns == before_mtime_ns
    with closing(sqlite3.connect(sidecar)) as db:
        raw_meta = db.execute("SELECT metadata FROM gppufs_entries WHERE path='readme.md'").fetchone()[0]
    assert 'sharepoint.com' not in raw_meta
    assert '"catalog"' not in raw_meta

    # Remote SharePoint & catalog:// browsing through the exact same GppuFileSystem instance
    m365_zip = 'm365://karelin/sharepoint/teams/AKIBA/files/Shared Documents/Creekview/map.zip'
    assert fs.ls(m365_zip, detail=False) == [f'{m365_zip}/layers']
    assert fs.ls('catalog://karelin/SharePoint/AKIBA/Creekview/map.zip', detail=False) == [
        'catalog://karelin/SharePoint/AKIBA/Creekview/map.zip/layers',
    ]
    # Recursive catalog ls excludes the directory itself (matching local gppufs ls(recurse=True) semantics)
    rec = fs.ls('catalog://karelin/SharePoint/AKIBA/Creekview', recurse=True, detail=False)
    assert 'catalog://karelin/SharePoint/AKIBA/Creekview' not in rec
    assert 'catalog://karelin/SharePoint/AKIBA/Creekview/readme.md' in rec
    assert 'catalog://karelin/SharePoint/AKIBA/Creekview/map.zip/layers/grid.shp' in rec


def test_gppufs_has_no_catalog_unless_one_is_named_and_reaches_only_one(tmp_path: Path, monkeypatch):
    assert GppuFileSystem().catalog is None
    GppuFileSystem.clear_instance_cache()
    monkeypatch.setitem(fsspec.config.conf, 'gppu', {'catalog': 'https://api.karel.in/ld/v1/fs'})
    fs = fsspec.filesystem('gppu')
    assert fs.catalog is not None
    assert GppuFileSystem(catalog='https://api.karel.in/ld/v1/fs') is fs
    with pytest.raises(ValueError):
        GppuFileSystem(catalog='https://elsewhere')


def test_a_folder_the_desktop_shows_is_listed_by_its_path_with_each_entrys_columns():
    app = FastAPI()
    app.mount('/lake/catalog', api(Held()))
    client = TestClient(app)
    assert client.get('/lake/catalog/columns').json() == [
        {'name': 'ContentType', 'label': 'Content Type'},
        {'name': '_StartDate', 'label': 'Start Date'},
        {'name': 'TaxYear', 'label': 'Tax Year'},
    ]
    rows = [json.loads(line) for line in client.get('/lake/catalog/entries', params={'path': 'Karelin/Statements/Statements'}).iter_lines()]
    assert [(row['name'], row['columns']) for row in rows] == [
        ('2019 Statements.pdf', {'ContentType': 'Statement', '_StartDate': '2019-01-01'}),
        ('Tax Forms', {'ContentType': 'Folder'}),
    ]


def test_a_columns_value_is_shown_as_text():
    assert _text('2019-12-31T19:52:07Z') == '2019-12-31'
    assert (_text(2023.0), _text(2.5), _text(None), _text('SunTrust')) == ('2023', '2.5', '', 'SunTrust')
    assert _text({'Label': 'Statement', 'WssId': 7, 'TermGuid': 'e7db99d3'}) == 'Statement'
    assert _text({'Url': 'https://karelin.sharepoint.com/x', 'Description': 'A2UDFJZW7PK5-793683518-112'}) == 'A2UDFJZW7PK5-793683518-112'
    assert _text([{'Label': 'a'}, {'Label': 'b'}]) == 'a, b'
    assert (label('_dlc_DocIdUrl'), label('Due_x0020_Date')) == ('dlc Doc Id Url', 'Due Date')


def test_a_path_is_in_the_location_whose_path_it_starts_with_longest():
    tree = paths(Held().locations())
    assert sorted(tree) == ['Karelin', 'Karelin/Statements', 'github (one)', 'github (two)']
    assert where(tree, 'Karelin/Statements/Statements/Tax Forms') == (tree['Karelin/Statements'], 'Statements/Tax Forms')
    assert where(tree, 'Nowhere/x') == (None, 'Nowhere/x')


def test_a_location_on_this_host_by_its_handlers_access_is_read_in_its_folder(tmp_path: Path):
    """A location whose uri names another host is read on this host in the folder its handler's access names here, and still named
    by its uri."""
    host = socket.gethostname().split('.')[0].casefold()
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'note.md').write_text('# note')
    records = [
        {'id': 'top', 'parent_id': None, 'status': 'active', 'flags': 0,
         'meta': {'display_name': 'Top', 'uri': 'file://elsewhere/srv/top', 'status': 'active'},
         'data': {'handler': {'access': {host: tmp_path.as_posix()}}}},
        {'id': 'inner', 'parent_id': 'top', 'status': 'active', 'flags': 0,
         'meta': {'display_name': 'Inner', 'uri': 'file://elsewhere/srv/top/sub', 'status': 'active'}, 'data': {}},
    ]
    found = locations(records)
    assert str(found.location('top').uri_of('sub')) == 'file://elsewhere/srv/top/sub'
    assert found.location('top').container('sub').ls(detail=False) == ['note.md']
    assert found.location('inner').container().ls(detail=False) == ['note.md']
