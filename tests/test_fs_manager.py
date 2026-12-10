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
    from gppu.fs.manager import _file_row_to_entry

    vid = _file_row_to_entry(
        {
            "id": "10020101-a255-0000-0000-000000000001",
            "type": "photo",
            "kind": "lrc_video",
            "title": "00000.MTS",
            "uri": "file://alex-pc/E:/Photos/Photos/2008/00000.MTS",
            "data": {"size": 12345},
            "meta": {"uri": "file://alex-pc/E:/Photos/Photos/2008/00000.MTS"},
        },
        location_id="loc-photos",
    )
    assert vid["metadata"]["type"] == "video"
    assert vid["metadata"]["kind"] == "lrc_video"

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
    )
    assert fld["inside"] == ""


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
        assert len(cat_roots) >= 3
        # Catalog root rolls up descendant locations' indexed file totals without inventing a fake root_folder
        alex_pc_root = next((r for r in cat_roots if r.get("canonical") == "file://alex-pc"), None)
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

        # 6. Error paths: missing location & missing folder return 404
        assert tc.get(f"/api/fs/indexer/location/{uuid.uuid4()}").status_code == 404
        assert tc.get("/api/fs/indexer/folder", params={"id": str(uuid.uuid4())}).status_code == 404
        assert tc.get("/api/fs/indexer/children", params={"location": str(uuid.uuid4())}).status_code == 404
