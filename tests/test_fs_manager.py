"""Tests for `gppu.fs.manager` (FileIndexer shared `d26` API + `D26FileIndexerClient`)."""

from __future__ import annotations

from datetime import datetime
import uuid

import pytest
from fastapi.testclient import TestClient

from gppu import glob
from gppu.fs.catalog import catalog as build_catalog
from gppu.fs.manager import (
    DEFAULT_D26_API_URL,
    D26FileIndexerClient,
    SpanRange,
    build_fileindexer_app,
    hydrate_span,
)


def test_client_prefix_normalization_for_ld_v1_and_d26() -> None:
    assert DEFAULT_D26_API_URL == "https://api.karel.in/ld/v1"

    cli_ld = D26FileIndexerClient("https://api.karel.in/ld/v1")
    assert cli_ld._origin == "https://api.karel.in"
    assert cli_ld.prefix == "/ld/v1/fs/indexer"

    cli_bare_api = D26FileIndexerClient("https://api.karel.in")
    assert cli_bare_api._origin == "https://api.karel.in"
    assert cli_bare_api.prefix == "/ld/v1/fs/indexer"

    cli_d26 = D26FileIndexerClient("https://d26.karel.in")
    assert cli_d26._origin == "https://d26.karel.in"
    assert cli_d26.prefix == "/api/fs/indexer"

    # End-to-end check against a FastAPI app mirroring /api/fs/indexer onto /ld/v1/fs/indexer
    from fastapi import FastAPI
    app = FastAPI()

    @app.get("/ld/v1/fs/indexer/stats")
    def ld_stats():
        return {"locations": 1, "folders": 2, "files": 3, "bytes": 4, "route": "ld_v1"}

    @app.get("/api/fs/indexer/stats")
    def api_stats():
        return {"locations": 1, "folders": 2, "files": 3, "bytes": 4, "route": "api"}

    with TestClient(app) as tc:
        assert D26FileIndexerClient("https://api.karel.in/ld/v1", client=tc).file_indexer_stats()["route"] == "ld_v1"
        assert D26FileIndexerClient("https://d26.karel.in", client=tc).file_indexer_stats()["route"] == "api"


def _d26_dsn() -> str:
    try:
        dsn = glob("connections/postgres/pg/databases/d26/uri")
    except Exception:
        dsn = None
    if not dsn:
        pytest.skip("d26 Postgres URI not configured in this environment")
    return str(dsn)


def test_hydrate_span_handles_none_dict_and_existing_range() -> None:
    assert hydrate_span(None) is None
    assert hydrate_span({}) is None
    r = hydrate_span({"lower": "2026-10-01T00:00:00+00:00", "upper": "2026-12-08T12:00:00+00:00"})
    assert isinstance(r, SpanRange)
    assert isinstance(r.lower, datetime) and isinstance(r.upper, datetime)
    assert hydrate_span(r) is r


def test_file_row_to_entry_maps_lrc_video_to_video_and_preserves_rel_path() -> None:
    from gppu.fs.manager import _file_row_to_entry, _serialize_span, _special_kind_for

    vid = _file_row_to_entry(
        {
            "id": "10020101-a255-0000-0000-000000000001",
            "type": "photo",
            "kind": "lrc_video",
            "title": "00000.MTS",
            "uri": "file://alex-pc/E:/Photos/Photos/2008/00000.MTS",
            "span_start": "1904-01-01T00:00:00+00:00",
            "span_end": "1904-01-01T00:00:01+00:00",
            "data": {"size": 12345},
            "meta": {"uri": "file://alex-pc/E:/Photos/Photos/2008/00000.MTS"},
        },
        location_id="loc-photos",
    )
    assert vid["metadata"]["type"] == "video"
    assert vid["metadata"]["kind"] == "lrc_video"
    assert vid["span"] is None  # QuickTime 1904-01-01 epoch placeholder suppressed

    sess = _file_row_to_entry(
        {
            "id": "10020101-a255-0000-0000-000000000003",
            "type": "session",
            "kind": None,
            "title": "Build an index + ui to display contents",
            "uri": "file://alex-pc/D:/Work/09/01/rollout-2026-09-01.jsonl",
            "data": {"size": 4096},
            "meta": {"uri": "file://alex-pc/D:/Work/09/01/rollout-2026-09-01.jsonl"},
        },
        location_id="loc-work",
    )
    assert sess["name"] == "rollout-2026-09-01.jsonl"
    assert sess["file_name"] == "rollout-2026-09-01"
    assert sess["extension"] == "jsonl"
    assert sess["metadata"]["session_title"] == "Build an index + ui to display contents"

    # Placeholder epoch dates rejected while real 1967-1979 scanned photos are preserved
    assert _serialize_span("1970-01-01T00:00:00+00:00", "1970-01-01T00:00:00+00:00") is None
    assert _serialize_span("1904-01-01T00:00:00+00:00", "1904-01-01T00:00:00+00:00", is_photo=True) is None
    assert _serialize_span("1967-07-01T00:00:00+00:00", "2026-09-08T00:00:00+00:00", is_photo=True) is not None

    # Dev kind normalized to "dev" (never "repos")
    assert _special_kind_for({"kind": "dev", "type": "location", "data": {}, "uri": "file://alex-pc/D:/Dev"}) == "dev"
    assert _special_kind_for({"kind": "repos", "type": "location", "data": {}, "uri": "file://alex-pc/D:/Dev"}) == "dev"

    fld = _file_row_to_entry(
        {
            "id": "10020101-a255-0000-0000-000000000002",
            "type": "folder",
            "kind": None,
            "title": "12",
            "uri": "smb://s1.karel.in/SD/2026.projects/12",
            "data": {"is_folder": True},
            "meta": {"uri": "smb://s1.karel.in/SD/2026.projects/12"},
        },
        location_id="loc-projects",
        child_agg={"folders": 0, "files": 42, "bytes": 0, "sized_files": 0, "span_start": None, "span_end": None},
    )
    assert fld["inside"] == ""
    assert fld["child_file_count"] == 42
    assert fld["total_size"] is None  # unsized indexed files don't lie as 0 B


def test_fs_manager_flag_masks_respect_ld_041_effect_and_visibility() -> None:
    from gppu.core import INACTIVE, OUT_OF_SIGHT
    from gppu.fs.manager import INACTIVE_MASK, OUT_OF_SIGHT_MASK, _load_locations_rows, _load_synced_links

    assert INACTIVE_MASK == int(INACTIVE) == 20
    assert OUT_OF_SIGHT_MASK == int(OUT_OF_SIGHT) == 30

    recorded: list[tuple[str, tuple]] = []

    class _FakeCursor:
        description = []
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, sql, params=()): recorded.append((sql, tuple(params)))
        def fetchall(self): return []

    class _FakeConn:
        def cursor(self): return _FakeCursor()

    con = _FakeConn()
    _load_synced_links(con)
    _load_locations_rows(con)

    # Operational synced_to link lookup excludes DELETED | ARCHIVED (20), keeping hidden & system (effect=Full)
    assert recorded[0][1] == (20,)
    # Default UI location listing excludes OUT_OF_SIGHT (30)
    assert recorded[1][1] == (30,)


def test_fileindexer_api_and_client_over_live_d26() -> None:
    dsn = _d26_dsn()
    app = build_fileindexer_app(dsn)

    with TestClient(app) as tc:
        cli = D26FileIndexerClient("http://testserver", host="alex-pc", client=tc)

        # 1. Locations list works directly with gppu.fs.catalog.catalog()
        locs = cli.locations()
        assert len(locs) >= 10
        cat = build_catalog(locs)
        assert len(cat.locations) >= 10

        # 2. Aggregate stats match FileIndexerApp contract
        stats = cli.file_indexer_stats()
        assert stats["locations"] >= 10
        assert stats["files"] > 0
        assert stats["folders"] > 0
        assert stats["bytes"] >= 0

        # 3. Root children for host view & catalog view
        host_roots = cli.file_indexer_children(view="host")
        assert len(host_roots) >= 3
        assert all(row["type"] == "location" for row in host_roots)
        assert all("summary" in row and "is_indexed" in row["summary"] for row in host_roots)
        assert all("special_kind" in row and "is_cloud_synced" in row for row in host_roots)

        # Disk/special roots on alex-pc: data (D:), E:, home (C:/Users/Alex)
        data_loc = next((r for r in host_roots if r.get("canonical") == "file://alex-pc/D:"), None)
        if data_loc is not None:
            assert data_loc["special_kind"] == "data"
            data_children = cli.file_indexer_children(location=data_loc["id"])
            od_loc = next((r for r in data_children if r.get("canonical") == "file://alex-pc/D:/OneDrive - Karelin"), None)
            assert od_loc is not None and od_loc["is_cloud_synced"] is True and od_loc["sync_provider"] == "OneDrive"
            assert od_loc["summary"]["is_indexed"] is True and od_loc["summary"]["file_count"] > 100
            obs_loc = next((r for r in data_children if r.get("canonical") == "file://alex-pc/D:/_"), None)
            assert obs_loc is not None and obs_loc["special_kind"] == "obsidian_vault" and obs_loc["sync_provider"] == "Obsidian"
            dev_loc = next((r for r in data_children if r.get("canonical") == "file://alex-pc/D:/Dev"), None)
        else:
            dev_loc = next((r for r in host_roots if r.get("canonical") == "file://alex-pc/D:/Dev"), None)

        cat_roots = cli.file_indexer_children(view="catalog")
        assert [r["id"] for r in cat_roots] == ["group:workstations", "group:servers", "group:clouds"]
        assert all(r["type"] == "group" for r in cat_roots)
        ws_roots = cli.file_indexer_children(location="group:workstations")
        srv_roots = cli.file_indexer_children(location="group:servers")
        cld_roots = cli.file_indexer_children(location="group:clouds")
        assert any(r.get("canonical") == "smb://s1.karel.in" for r in srv_roots)
        assert any(str(r.get("canonical") or "").startswith("m365://") for r in cld_roots)
        # Catalog root rolls up descendant locations' indexed file totals without inventing a fake root_folder
        alex_pc_root = next((r for r in ws_roots if r.get("canonical") == "file://alex-pc"), None)
        if alex_pc_root is not None:
            assert alex_pc_root["summary"]["is_indexed"] is True
            assert alex_pc_root["summary"]["file_count"] > 100
            assert alex_pc_root["has_root_folder"] is False

        # 4. Location details + SpanRange hydration + subtree aggregation
        first_loc_id = host_roots[0]["id"]
        loc_detail = cli.file_indexer_location(first_loc_id)
        assert loc_detail["id"] == first_loc_id
        details = loc_detail["details"]
        assert {"span", "folder_count", "file_count", "total_size", "session_count", "recognized_sets"} <= set(details)
        if details["span"] is not None:
            assert isinstance(details["span"], SpanRange)

        if dev_loc is not None:
            assert dev_loc["summary"]["file_count"] > 100
            dev_detail = cli.file_indexer_location(dev_loc["id"])
            assert dev_detail["details"]["folder_count"] > 10
            assert dev_detail["details"]["file_count"] > 100

        # 5. Drill into a location -> folder -> nested subfolder and verify file_indexer_folder preserves owning location_id
        nested_checked = False
        if dev_loc is not None:
            kids = cli.file_indexer_children(location=dev_loc["id"])
            for fld in (k for k in kids if k["type"] == "folder" and k.get("child_folder_count", 0) > 0):
                sub_kids = cli.file_indexer_children(folder=fld["id"])
                sub_fld = next((s for s in sub_kids if s["type"] == "folder"), None)
                if sub_fld is not None:
                    assert sub_fld["file_location_id"] == dev_loc["id"]
                    fetched = cli.file_indexer_folder(sub_fld["id"])
                    assert fetched["id"] == sub_fld["id"]
                    assert fetched["file_location_id"] == dev_loc["id"], "nested folder lost owning location_id on refresh"
                    if sub_fld.get("uri"):
                        by_uri = cli.file_indexer_folder(sub_fld["uri"])
                        assert by_uri["file_location_id"] == dev_loc["id"]
                    # Must be resolvable via file_indexer_location without 404
                    owner = cli.file_indexer_location(fetched["file_location_id"])
                    assert owner["id"] == dev_loc["id"]
                    nested_checked = True
                    break
        assert nested_checked, "expected a nested folder under file://alex-pc/D:/Dev in d26.fs"

        # 6. Flat-ingested hierarchy rollups, valid spans, dev kind, and virtual folder drill-down
        if data_loc is not None:
            if data_loc.get("span") is not None and data_loc["span"].lower is not None:
                assert data_loc["span"].lower.year > 1980
            assert dev_loc is not None and dev_loc["special_kind"] == "dev"
            work_loc = next((r for r in data_children if r.get("canonical") == "file://alex-pc/D:/Work"), None)
            if work_loc is not None:
                # Richer local index wins over sparse remote sync (D:/Work has > 500 local files vs 20 remote)
                assert work_loc["summary"]["file_count"] > 500
                work_kids = cli.file_indexer_children(location=work_loc["id"])
                assert all(k["type"] != "file" or k["metadata"].get("type") != "session" for k in work_kids)
            relog_loc = next((r for r in data_children if r.get("canonical") == "file://alex-pc/D:/[RELOG]"), None)
            if relog_loc is not None and relog_loc.get("span") is not None and relog_loc["span"].lower is not None:
                assert relog_loc["span"].lower.year > 1980

        e_loc = next((r for r in host_roots if r.get("canonical") == "file://alex-pc/E:"), None)
        if e_loc is not None:
            if e_loc.get("span") is not None and e_loc["span"].lower is not None:
                assert e_loc["span"].lower.year >= 1960
            e_kids = cli.file_indexer_children(location=e_loc["id"])
            photos_loc = next((r for r in e_kids if r.get("canonical") == "file://alex-pc/E:/Photos/Photos"), None)
            assert photos_loc is not None
            photos_kids = cli.file_indexer_children(location=photos_loc["id"])
            # Zero flat-dumped leaf files at Photos root; real top folders rolled up as indexed virtual folders
            assert not any(k["type"] == "file" for k in photos_kids)
            folder_by_name = {k["name"]: k for k in photos_kids if k["type"] == "folder"}
            assert {"AKIBA", "Alex", "GGG", "Inbox"} <= set(folder_by_name)
            assert folder_by_name["Alex"]["child_file_count"] > 50_000
            assert folder_by_name["GGG"]["child_file_count"] > 50
            # Drill down virtual folder URI all the way to real files & refresh via file_indexer_folder
            ggg_refreshed = cli.file_indexer_folder(folder_by_name["GGG"]["id"])
            assert ggg_refreshed["child_file_count"] == folder_by_name["GGG"]["child_file_count"]
            ggg_kids = cli.file_indexer_children(folder=folder_by_name["GGG"]["id"])
            assert any(k["type"] == "folder" for k in ggg_kids)

        # 7. Error paths: missing location & missing folder return 404
        assert tc.get(f"/api/fs/indexer/location/{uuid.uuid4()}").status_code == 404
        assert tc.get("/api/fs/indexer/folder", params={"id": str(uuid.uuid4())}).status_code == 404
        assert tc.get("/api/fs/indexer/children", params={"location": str(uuid.uuid4())}).status_code == 404


def test_location_category_separates_workstations_servers_and_clouds() -> None:
    from gppu.fs.manager import location_category

    assert location_category({"uri": "file://alex-pc", "kind": "host"}) == "workstation"
    assert location_category({"uri": "lrc://alex-pc/Catalog", "kind": "lightroom_catalog"}) == "workstation"
    assert location_category({"uri": "smb://s1.karel.in", "kind": "host"}) == "server"
    assert location_category({"uri": "openviking://karelin", "kind": "openviking"}) == "server"
    assert location_category({"uri": "m365://karelin", "kind": "m365_tenant"}) == "cloud"
    assert location_category({"uri": "git://github.com/akarelin", "kind": "git"}) == "cloud"
    assert location_category({"uri": "gd://karelin", "kind": "google_drive"}) == "cloud"
    assert location_category({"uri": "s3://alex-archive-bucket", "kind": "s3_bucket"}) == "cloud"
    assert location_category({"uri": "azure://alexstorage/backups", "kind": "azure_bucket"}) == "cloud"


def test_manual_folder_ignore_toggle_and_list_roundtrip() -> None:
    import psycopg
    from psycopg.rows import dict_row
    from gppu.fs.manager import list_ignored_uris, set_folder_ignored

    dsn = _d26_dsn()
    tok = uuid.uuid4().hex[:8]
    test_uri = f"smb://s1.karel.in/homes/_pytest_ignore_{tok}"
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=False) as con:
        try:
            r1 = set_folder_ignored(con, uri=test_uri, ignored=True, name=f"_pytest_ignore_{tok}")
            assert r1["ok"] is True and r1["ignored"] is True and r1["uri"] == test_uri
            assert test_uri in list_ignored_uris(con)

            r2 = set_folder_ignored(con, uri=test_uri, ignored=False)
            assert r2["ok"] is True and r2["ignored"] is False
            assert test_uri not in list_ignored_uris(con)
        finally:
            con.rollback()


def test_file_row_to_entry_uses_disk_basename_for_named_folders() -> None:
    from gppu.fs.manager import _file_row_to_entry

    ent = _file_row_to_entry(
        {
            "id": "10020101-a256-80fa-aa0e-b981e3048641",
            "type": "folder",
            "kind": "obsidian_folder",
            "title": "Obsidian Meta-Systems Projects (D:\\_\\_Projects)",
            "uri": "obsidian://_/_Projects",
            "data": {"rel_path": "_Projects", "is_folder": True},
            "meta": {"uri": "obsidian://_/_Projects", "slug": "projects-obsidian-meta"},
        },
        location_id="10010101-a256-80fa-a809-ab53fdd6a4ac",
        child_agg={"folders": 9, "files": 75, "bytes": 959100},
    )
    assert ent["name"] == "_Projects"
    assert ent["path"] == "_Projects"
    assert ent["metadata"]["display_title"] == "Obsidian Meta-Systems Projects (D:\\_\\_Projects)"
    assert ent["metadata"]["named_folder_slug"] == "projects-obsidian-meta"


def test_file_row_to_entry_exposes_markdown_frontmatter_tags_and_error() -> None:
    from gppu.fs.manager import _file_row_to_entry

    ent = _file_row_to_entry(
        {
            "id": "10020101-a256-80fa-aa0e-b981e3048642",
            "type": "markdown",
            "kind": None,
            "title": "Linked Data.md",
            "uri": "obsidian://_/_Standards/Linked Data/Linked Data.md",
            "data": {"size": 1234, "doc_title": "Linked Data Spec"},
            "meta": {
                "uri": "obsidian://_/_Standards/Linked Data/Linked Data.md",
                "frontmatter": {"class": "Standard", "status": "active", "byAlex": True},
                "tags": ["ld", "spec"],
                "obsidian": {"vault": "_"},
            },
        },
        location_id="loc-obs",
    )
    assert ent["metadata"]["frontmatter"] == {"class": "Standard", "status": "active", "byAlex": True}
    assert ent["metadata"]["tags"] == ["ld", "spec"]
    assert ent["metadata"]["doc_title"] == "Linked Data Spec"
    assert ent["metadata"]["obsidian"] == {"vault": "_"}

    err_ent = _file_row_to_entry(
        {
            "id": "10020101-a256-80fa-aa0e-b981e3048643",
            "type": "markdown",
            "kind": None,
            "title": "Broken.md",
            "uri": "file://alex-pc/D:/Notes/Broken.md",
            "data": {"size": 40, "frontmatter_error": "MarkdownHandler: ValueError: no closing ---"},
            "meta": {"uri": "file://alex-pc/D:/Notes/Broken.md"},
        },
        location_id="loc-notes",
    )
    assert err_ent["metadata"]["frontmatter_error"] == "MarkdownHandler: ValueError: no closing ---"


def test_fileindexer_progress_returns_s1_m365_locations_and_route() -> None:
    from fastapi.testclient import TestClient
    from gppu.fs.manager import D26FileIndexerClient, build_fileindexer_app

    dsn = _d26_dsn()
    app = build_fileindexer_app(dsn, prefix="/api/fs/indexer")
    with TestClient(app) as tc:
        cli = D26FileIndexerClient("http://testserver", client=tc)
        prog = cli.file_indexer_progress(include_dagster=False)
        assert "s1" in prog and "m365" in prog and "locations" in prog and "recent_ingests" in prog
        assert prog["s1"]["sd_server_nodes"] > 0
        assert prog["s1"]["sd_effective_pct_nodes"] is not None
        loc_names = {loc["name"] for loc in prog["locations"]}
        assert {"alex-pc", "alex-laptop", "alex-mac", "s1", "OpenViking"} <= loc_names
        ov = next(loc for loc in prog["locations"] if loc["name"] == "OpenViking")
        assert ov["indexed"] is True and ov["files"] > 0
        mac = next(loc for loc in prog["locations"] if loc["name"] == "alex-mac")
        assert mac["indexed"] is True and mac["last_ingest_at"] is not None
        gd = next(loc for loc in prog["locations"] if loc["name"] == "Google Drive")
        assert gd["indexed"] is True and gd["files"] > 0
        lrc = next(loc for loc in prog["locations"] if loc["name"] == "Lightroom Classic")
        assert lrc["indexed"] is True and lrc["files"] > 0

        # Catalog tree rollups stay consistent with progress for OpenViking (status='new' folders),
        # Lightroom Classic (catalog_uri library), and karelin OneDrive for Business.
        ws_kids = cli.file_indexer_children(location="group:workstations")
        lrc_node = next(loc for loc in ws_kids if loc["name"] == "Lightroom Classic")
        assert lrc_node["summary"]["file_count"] > 1000
        assert lrc_node["has_child_locations"] is True

        srv_kids = cli.file_indexer_children(location="group:servers")
        ov_node = next(loc for loc in srv_kids if loc["name"] == "OpenViking")
        assert ov_node["summary"]["file_count"] > 1000

        cloud_kids = cli.file_indexer_children(location="group:clouds")
        kar_node = next(loc for loc in cloud_kids if loc["name"] == "karelin")
        assert kar_node["summary"]["file_count"] > 1000


def test_dropbox_location_classification_sync_and_ignores(tmp_path) -> None:
    from gppu.fs.handlers import probe
    from gppu.fs.identify import IGNORED_DIR_NAMES
    from gppu.fs.manager import (
        _location_entry_dict,
        _special_kind_for,
        _sync_provider_for,
        location_category,
    )

    cloud_row = {
        "id": "10010101-a281-8d00-0000-000000000001",
        "parent_id": None,
        "type": "location",
        "kind": "dropbox",
        "title": "Dropbox",
        "uri": "dropbox://karelin",
        "data": {"scheme": "dropbox", "service": "dropbox"},
        "meta": {"uri": "dropbox://karelin"},
    }
    local_row = {
        "id": "10010101-a281-8d00-0000-000000000002",
        "parent_id": "10010101-a261-8203-9fe3-bbf64504af92",
        "type": "location",
        "kind": "local_folder",
        "title": "DropBox",
        "uri": "file://alex-pc/D:/DropBox",
        "data": {"host": "alex-pc", "scheme": "file", "local_path": "D:/DropBox", "sync_client": "dropbox"},
        "meta": {"uri": "file://alex-pc/D:/DropBox"},
    }
    synced = {
        "id": cloud_row["id"],
        "uri": "dropbox://karelin",
        "title": "Dropbox",
        "kind": "dropbox",
        "provider": _sync_provider_for("dropbox://karelin", "dropbox"),
    }

    assert synced["provider"] == "Dropbox"
    assert _sync_provider_for("dropbox://karelin/docs", None) == "Dropbox"
    assert location_category(cloud_row) == "cloud"
    assert location_category(local_row) == "workstation"
    assert _special_kind_for(cloud_row) == "dropbox"

    cloud_entry = _location_entry_dict(cloud_row, has_children=False, agg=None, host_name="alex-pc")
    assert cloud_entry["location_category"] == "cloud"
    assert cloud_entry["special_kind"] == "dropbox"
    assert cloud_entry["sync_provider"] == "Dropbox"
    assert cloud_entry["is_cloud_synced"] is True

    local_entry = _location_entry_dict(local_row, has_children=False, agg=None, host_name="alex-pc", synced=synced)
    assert local_entry["location_category"] == "workstation"
    assert local_entry["sync_provider"] == "Dropbox"
    assert local_entry["synced_to_uri"] == "dropbox://karelin"
    assert local_entry["is_cloud_synced"] is True

    assert ".dropbox.cache" in IGNORED_DIR_NAMES
    db_file = tmp_path / ".dropbox"
    db_file.write_text("info", encoding="utf-8")
    db_attr = tmp_path / ".dropbox.attr"
    db_attr.write_text("attr", encoding="utf-8")
    db_cache = tmp_path / ".dropbox.cache"
    db_cache.mkdir()
    assert probe(db_file).type == "ignored"
    assert probe(db_attr).type == "ignored"
    assert probe(db_cache).type == "ignored"


def test_fileindexer_search_ignored_items_and_fast_rollup_tree_over_live_d26() -> None:
    import time

    dsn = _d26_dsn()
    app = build_fileindexer_app(dsn)

    with TestClient(app) as tc:
        cli = D26FileIndexerClient("http://testserver", host="alex-pc", client=tc)

        # 1. Shared FTS search across locations + files (with kind & location scoping and error validation)
        res = cli.file_indexer_search("Linked Data", limit=20)
        assert res["query"] == "Linked Data"
        assert res["total"] > 0 and len(res["items"]) == res["total"]
        assert any(it.get("type") in ("file", "folder", "location") for it in res["items"])

        loc_only = cli.file_indexer_search("alex-pc", kind="location", limit=10)
        assert loc_only["total"] > 0
        assert all(it["type"] == "location" for it in loc_only["items"])

        scoped = cli.file_indexer_search("README", location="file://alex-pc/D:/Dev", limit=10)
        assert scoped["location"] == "file://alex-pc/D:/Dev"
        assert isinstance(scoped["items"], list)

        assert tc.get("/api/fs/indexer/search", params={"q": "   "}).status_code == 422
        assert tc.get("/api/fs/indexer/search", params={"q": "test", "location": str(uuid.uuid4())}).status_code == 404

        # 2. /ignored returns both `uris` and declarative dashboard-compatible `items`
        ign_resp = tc.get("/api/fs/indexer/ignored")
        assert ign_resp.status_code == 200
        ign_body = ign_resp.json()
        assert ign_body["total"] == len(ign_body["uris"]) == len(ign_body["items"])
        assert cli.file_indexer_ignored() == ign_body["uris"]

        # 3. Enriched rollup keeps children(host/catalog) and location(D:) fast (<1.5s vs prior >30s timeout)
        warm_roots = cli.file_indexer_children(view="host")  # warm in-memory rollup
        d_loc = next(r for r in warm_roots if r.get("canonical") == "file://alex-pc/D:")
        t0 = time.perf_counter()
        host_roots = cli.file_indexer_children(view="host")
        cat_roots = cli.file_indexer_children(view="catalog")
        d_detail = cli.file_indexer_location(d_loc["id"])
        dt = time.perf_counter() - t0
        assert dt < 1.5, f"children(host/catalog)+location(D:) took {dt:.3f}s (expected <1.5s from cached rollup)"
        assert len(host_roots) >= 3
        assert [g["id"] for g in cat_roots] == ["group:workstations", "group:servers", "group:clouds"]
        assert d_detail["details"]["file_count"] > 100_000
        assert len(d_detail["details"]["recognized_sets"]) > 0






