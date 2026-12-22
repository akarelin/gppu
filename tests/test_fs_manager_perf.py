"""Performance, planner, and SWR cache regression tests for `gppu.fs.manager`."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import threading
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from gppu import glob
from gppu.fs.manager import (
    _FS_ROLLUP_PG_SETTINGS,
    FOLDER_TYPES,
    FS_ROLLUP_CACHE_TABLE_KEY,
    INACTIVE_MASK,
    _exec_rows_with_pg_settings,
    _pg_cache_key,
    fileindexer_progress,
    fileindexer_stats,
    invalidate_fileindexer_cache,
    register_fileindexer_routes,
)


def _d26_dsn() -> str:
    try:
        dsn = glob("connections/postgres/pg/databases/d26/uri")
    except Exception:
        dsn = None
    if not dsn:
        pytest.skip("d26 Postgres URI not configured in this environment")
    return str(dsn)


class _FakeInfo:
    def __init__(self, dbname: str = "d26_test", host: str = "localhost", port: int = 5432) -> None:
        self.dbname = dbname
        self.host = host
        self.port = port


class _RecordingCursor:
    def __init__(self, con: "_FakePGConn") -> None:
        self._con = con
        self.description: list[tuple[str]] = []
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> "_RecordingCursor":
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = ()) -> None:
        self._con.executed.append((sql, tuple(params) if isinstance(params, (list, tuple)) else params))
        low = " ".join(sql.lower().split())
        if "select k, current_setting(k)" in low:
            self.description = [("k",), ("v",)]
            self._rows = [{"k": k, "v": self._con.gucs.get(k, "default")} for k in params[0]]
        elif "select set_config(" in low:
            for k, v in zip(params[0], params[1]):
                self._con.gucs[k] = v
            self.description = [("set_config",)]
            self._rows = [{"set_config": "ok"}]
        elif low in ("begin read only", "rollback") or low.startswith(("savepoint ", "release savepoint ", "rollback to savepoint ")):
            self.description = []
            self._rows = []
        elif "to_regclass('cache.ld_table_stats')" in low:
            has_table = self._con.persisted_cache is not None
            if "can_write" in low:
                self.description = [("has_table",), ("is_ro",), ("can_write",)]
                self._rows = [{
                    "has_table": has_table,
                    "is_ro": bool(self._con.read_only),
                    "can_write": has_table and bool(self._con.can_write_cache),
                }]
            else:
                self.description = [("has_table",), ("can_read",)]
                self._rows = [{"has_table": has_table, "can_read": has_table}]
        elif "from cache.ld_table_stats" in low:
            self._con.cache_reads += 1
            store = self._con.persisted_cache
            self.description = [("stats_json",), ("updated_epoch",)]
            if store is not None and params and params[0] in store:
                payload, epoch = store[params[0]]
                self._rows = [{"stats_json": payload, "updated_epoch": epoch}]
            else:
                self._rows = []
        elif "insert into cache.ld_table_stats" in low:
            self._con.cache_writes += 1
            if self._con.persist_hook is not None:
                self._con.persist_hook()
            if self._con.persisted_cache is not None:
                tname, raw_json, epoch = params
                existing = self._con.persisted_cache.get(tname)
                if existing is None or existing[1] <= float(epoch):
                    self._con.persisted_cache[tname] = (json.loads(raw_json), float(epoch))
            self.description = []
            self._rows = []
        elif "from only fs.locations" in low and "count(*)" in low:
            self.description = [("locations",)]
            self._rows = [{"locations": len(self._con.locations)}]
        elif "from only fs.locations" in low:
            self.description = [
                ("id",), ("parent_id",), ("type",), ("kind",), ("status",),
                ("flags",), ("title",), ("uri",), ("data",), ("meta",), ("created",), ("updated",),
            ]
            self._rows = list(self._con.locations)
        elif "from only fs.links" in low:
            self.description = [("from_id",), ("to_id",)]
            self._rows = []
        elif "from only fs.instances" in low:
            self.description = [("host",), ("uri",), ("ingested_at",), ("rows",)]
            self._rows = []
        elif "from only fs.files" in low:
            self._con.rollup_calls += 1
            if self._con.rollup_hook is not None:
                self._con.rollup_hook()
            self.description = [
                ("root_host",), ("location_uri",), ("s1_share",), ("has_uri",),
                ("nodes",), ("files",), ("bytes",), ("last_updated",),
                ("vis_folders",), ("vis_files",), ("vis_bytes",),
                ("vis_notes",), ("vis_sessions",),
                ("first_modified",), ("last_modified",), ("vis_last_seen",),
            ]
            self._rows = list(self._con.rollup_rows)
        else:
            self.description = []
            self._rows = []

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class _FakePGConn:
    def __init__(
        self,
        *,
        with_info: bool = True,
        dbname: str = "d26_unit_test",
        autocommit: bool = False,
        read_only: bool = False,
        can_write_cache: bool = True,
        persisted_cache: dict[str, tuple[dict[str, Any], float]] | None = None,
        persist_hook: Any = None,
        rollup_rows: list[dict[str, Any]] | None = None,
        rollup_hook: Any = None,
    ) -> None:
        if with_info:
            self.info = _FakeInfo(dbname=dbname)
        self.autocommit = autocommit
        self.read_only = read_only
        self.can_write_cache = can_write_cache
        self.persisted_cache = persisted_cache
        self.persist_hook = persist_hook
        self.commits = 0
        self.cache_reads = 0
        self.cache_writes = 0
        self.gucs = {
            "enable_sort": "on",
            "jit": "on",
            "work_mem": "4MB",
            "max_parallel_workers_per_gather": "2",
            "statement_timeout": "30s",
        }
        self.executed: list[tuple[str, Any]] = []
        self.rollup_calls = 0
        self.rollup_hook = rollup_hook
        now = datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc)
        self.locations = [
            {
                "id": "10010101-0000-0000-0000-000000000001",
                "parent_id": None,
                "type": "host",
                "kind": "synology_nas",
                "status": "active",
                "flags": 0,
                "title": "s1",
                "uri": "smb://s1.karel.in",
                "data": {},
                "meta": {"uri": "smb://s1.karel.in"},
                "created": now,
                "updated": now,
            },
            {
                "id": "10010101-0000-0000-0000-000000000002",
                "parent_id": "10010101-0000-0000-0000-000000000001",
                "type": "share",
                "kind": "synology_drive_share",
                "status": "active",
                "flags": 0,
                "title": "SD",
                "uri": "smb://s1.karel.in/SD",
                "data": {"node_count": 1000},
                "meta": {"uri": "smb://s1.karel.in/SD"},
                "created": now,
                "updated": now,
            },
        ]
        self.rollup_rows = rollup_rows if rollup_rows is not None else [
            {
                "root_host": "smb://s1.karel.in",
                "location_uri": "smb://s1.karel.in/SD",
                "s1_share": "SD",
                "has_uri": True,
                "nodes": 500,
                "files": 420,
                "bytes": 987654321,
                "last_updated": now,
                "vis_folders": 80,
                "vis_files": 420,
                "vis_bytes": 987654321,
                "vis_notes": 12,
                "vis_sessions": 5,
                "first_modified": datetime(2025, 1, 1, tzinfo=timezone.utc),
                "last_modified": now,
                "vis_last_seen": now,
            },
            # Row with no URI contributes to fileindexer_stats but is excluded from progress agg_rows
            {
                "root_host": "//",
                "location_uri": "",
                "s1_share": "",
                "has_uri": False,
                "nodes": 10,
                "files": 8,
                "bytes": 1000,
                "last_updated": now,
                "vis_folders": 2,
                "vis_files": 8,
                "vis_bytes": 1000,
                "vis_notes": 1,
                "vis_sessions": 0,
                "first_modified": datetime(2024, 6, 1, tzinfo=timezone.utc),
                "last_modified": now,
                "vis_last_seen": now,
            },
        ]

    def cursor(self) -> _RecordingCursor:
        return _RecordingCursor(self)

    def commit(self) -> None:
        self.commits += 1


def test_exec_rows_with_pg_settings_restores_gucs_and_handles_autocommit() -> None:
    # 1. Non-autocommit real PG connection: saves, sets, runs query, restores original GUCs
    con = _FakePGConn(with_info=True, autocommit=False)
    con.gucs["work_mem"] = "16MB"
    _exec_rows_with_pg_settings(con, "SELECT 1 FROM ONLY fs.files", (), _FS_ROLLUP_PG_SETTINGS)
    assert con.gucs == {
        "enable_sort": "on",
        "jit": "on",
        "work_mem": "16MB",
        "max_parallel_workers_per_gather": "2",
        "statement_timeout": "30s",
    }
    sqls = [" ".join(s.lower().split()) for s, _ in con.executed]
    assert any("select set_config(" in s for s in sqls)
    assert not any("begin read only" in s for s in sqls)

    # 2. Autocommit real PG connection: wraps in BEGIN READ ONLY ... ROLLBACK
    ac_con = _FakePGConn(with_info=True, autocommit=True)
    _exec_rows_with_pg_settings(ac_con, "SELECT 1 FROM ONLY fs.files", (), _FS_ROLLUP_PG_SETTINGS)
    ac_sqls = [" ".join(s.lower().split()) for s, _ in ac_con.executed]
    assert ac_sqls[0] == "begin read only"
    assert ac_sqls[-1] == "rollback"

    # 3. Mock connection without .info: skips set_config completely
    mock_con = _FakePGConn(with_info=False)
    assert _pg_cache_key(mock_con) is None
    _exec_rows_with_pg_settings(mock_con, "SELECT 1 FROM ONLY fs.files", (), _FS_ROLLUP_PG_SETTINGS)
    assert len(mock_con.executed) == 1


def test_shared_rollup_cache_swr_stampede_and_invalidation() -> None:
    cache_key = "unit:5432/shared_rollup_test"
    invalidate_fileindexer_cache(cache_key)
    try:
        con = _FakePGConn(with_info=True, dbname="shared_rollup_test")
        # 1. First call to progress executes rollup ONCE and warms stats too
        p1 = fileindexer_progress(con, include_dagster=False, cache_key=cache_key)
        assert con.rollup_calls == 1
        assert p1["s1"]["direct_files"] == 420
        assert p1["s1"]["direct_bytes"] == 987654321
        assert p1["s1"]["sd_pct_nodes"] == 50.0

        # 2. Immediate second progress call and stats call hit shared cache (ZERO extra fs.files scans)
        p2 = fileindexer_progress(con, include_dagster=False, cache_key=cache_key)
        st = fileindexer_stats(con, cache_key=cache_key)
        assert con.rollup_calls == 1
        assert p2["s1"]["direct_files"] == 420
        assert st["locations"] == 2
        assert st["folders"] == 82   # 80 + 2 (includes has_uri=False row)
        assert st["files"] == 428    # 420 + 8
        assert st["bytes"] == 987655321
        assert st["notes"] == 13
        assert st["sessions"] == 5
        assert st["first_modified"] == "2024-06-01T00:00:00+00:00"

        # 3. refresh=True forces a fresh DB query
        fileindexer_progress(con, include_dagster=False, refresh=True, cache_key=cache_key)
        assert con.rollup_calls == 2

        # 4. Stale-while-revalidate returns immediately and refreshes via refresh_connect on a background thread
        bg_done = threading.Event()
        bg_con = _FakePGConn(with_info=True, dbname="shared_rollup_test")
        bg_con.rollup_rows[0]["files"] = 777
        bg_con.rollup_rows[0]["vis_files"] = 777

        @contextmanager
        def refresh_connect():
            try:
                yield bg_con
            finally:
                bg_done.set()

        # soft_ttl_s very small so entry is immediately stale but within hard_ttl_s
        time.sleep(0.02)
        p_stale = fileindexer_progress(
            con,
            include_dagster=False,
            cache_key=cache_key,
            soft_ttl_s=0.001,
            hard_ttl_s=60.0,
            refresh_connect=refresh_connect,
        )
        assert p_stale["s1"]["direct_files"] == 420  # served immediately from cache
        assert bg_done.wait(timeout=5.0), "background SWR refresh did not complete"
        # Allow cache store right after context exit
        for _ in range(50):
            p_fresh = fileindexer_progress(con, include_dagster=False, cache_key=cache_key)
            if p_fresh["s1"]["direct_files"] == 777:
                break
            time.sleep(0.01)
        assert p_fresh["s1"]["direct_files"] == 777
        assert bg_con.rollup_calls == 1
        assert con.rollup_calls == 2  # foreground con was never touched by background thread

        # 5. Concurrent cold stampede: only ONE rollup query runs across 4 concurrent callers
        invalidate_fileindexer_cache(cache_key)
        started = threading.Event()
        release = threading.Event()
        call_counter = {"n": 0}
        counter_lock = threading.Lock()

        def _slow_hook() -> None:
            with counter_lock:
                call_counter["n"] += 1
            started.set()
            release.wait(timeout=5.0)

        results: list[int] = []
        errors: list[Exception] = []

        def _worker() -> None:
            try:
                wcon = _FakePGConn(with_info=True, dbname="shared_rollup_test", rollup_hook=_slow_hook)
                res = fileindexer_progress(wcon, include_dagster=False, cache_key=cache_key)
                results.append(res["s1"]["direct_files"])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        threads[0].start()
        assert started.wait(timeout=5.0)
        for t in threads[1:]:
            t.start()
        time.sleep(0.05)
        release.set()
        for t in threads:
            t.join(timeout=5.0)
        assert not errors
        assert results == [420, 420, 420, 420]
        assert call_counter["n"] == 1
    finally:
        invalidate_fileindexer_cache(cache_key)


def test_register_fileindexer_routes_supports_refresh_and_exposes_warm_hook() -> None:
    dbname = "route_test_db"
    cache_key = f"localhost:5432/{dbname}"
    invalidate_fileindexer_cache(cache_key)
    con = _FakePGConn(with_info=True, dbname=dbname)

    @contextmanager
    def connect():
        yield con

    app = FastAPI()
    register_fileindexer_routes(app, connect, prefix="/api/fs/indexer")
    assert callable(getattr(app.state, "warm_fileindexer_progress", None))

    try:
        with TestClient(app) as tc:
            app.state.warm_fileindexer_progress()
            assert con.rollup_calls == 1
            r1 = tc.get("/api/fs/indexer/progress", params={"include_dagster": "false"})
            assert r1.status_code == 200
            assert con.rollup_calls == 1
            r2 = tc.get("/api/fs/indexer/stats")
            assert r2.status_code == 200
            assert con.rollup_calls == 1
            r3 = tc.get("/api/fs/indexer/progress", params={"include_dagster": "false", "refresh": "true"})
            assert r3.status_code == 200
            assert con.rollup_calls == 2
    finally:
        invalidate_fileindexer_cache(cache_key)


def _generic_rollup_rows(files: int = 420) -> list[dict[str, Any]]:
    now = datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc)
    return [
        {
            "root_host": "smb://nas.example.test",
            "location_uri": "smb://nas.example.test/data",
            "s1_share": "",
            "has_uri": True,
            "nodes": files + 80,
            "files": files,
            "bytes": files * 1000,
            "last_updated": now,
            "vis_folders": 80,
            "vis_files": files,
            "vis_bytes": files * 1000,
            "vis_notes": 12,
            "vis_sessions": 5,
            "first_modified": datetime(2025, 1, 1, tzinfo=timezone.utc),
            "last_modified": now,
            "vis_last_seen": now,
        },
    ]


def test_persisted_rollup_survives_cold_restart_without_scanning_fs_files() -> None:
    dbname = "persist_restart_test_db"
    cache_key = f"localhost:5432/{dbname}"
    invalidate_fileindexer_cache(cache_key)
    persisted_store: dict[str, tuple[dict[str, Any], float]] = {}

    try:
        # Process 1 computes the rollup once and persists it into cache.ld_table_stats
        con1 = _FakePGConn(
            with_info=True,
            dbname=dbname,
            autocommit=True,
            persisted_cache=persisted_store,
            rollup_rows=_generic_rollup_rows(files=512),
        )
        st1 = fileindexer_stats(con1, cache_key=cache_key)
        assert con1.rollup_calls == 1
        assert con1.cache_writes == 1
        assert FS_ROLLUP_CACHE_TABLE_KEY in persisted_store
        assert st1["files"] == 512
        assert st1["stale"] is False
        assert st1["refreshing"] is False
        assert st1["cached_at"] is not None
        assert st1["refresh_error"] is None

        # Simulate cold container restart: clear in-memory cache completely
        invalidate_fileindexer_cache(cache_key)

        # Process 2 loads directly from cache.ld_table_stats with ZERO fs.files scans
        con2 = _FakePGConn(
            with_info=True,
            dbname=dbname,
            autocommit=True,
            persisted_cache=persisted_store,
            rollup_rows=_generic_rollup_rows(files=999),
        )
        p2 = fileindexer_progress(con2, include_dagster=False, cache_key=cache_key)
        st2 = fileindexer_stats(con2, cache_key=cache_key)
        assert con2.rollup_calls == 0
        assert con2.cache_reads == 1
        assert st2["files"] == 512
        assert p2["stale"] is False
        assert p2["refreshing"] is False
        assert p2["cached_at"] == st1["cached_at"]
        assert p2["refresh_error"] is None
    finally:
        invalidate_fileindexer_cache(cache_key)


def test_stale_persisted_rollup_serves_immediately_and_refreshes_in_background() -> None:
    dbname = "persist_swr_test_db"
    cache_key = f"localhost:5432/{dbname}"
    invalidate_fileindexer_cache(cache_key)
    old_epoch = round(time.time() - 7200.0, 3)  # 2 hours old (beyond both soft and legacy hard TTL)
    persisted_store: dict[str, tuple[dict[str, Any], float]] = {
        FS_ROLLUP_CACHE_TABLE_KEY: (
            {
                "agg_rows": [
                    {
                        "root_host": "smb://nas.example.test",
                        "location_uri": "smb://nas.example.test/data",
                        "s1_share": "",
                        "nodes": 400,
                        "files": 320,
                        "bytes": 320000,
                        "last_updated": "2026-12-17T07:00:00+00:00",
                    }
                ],
                "stats": {
                    "folders": 80,
                    "files": 320,
                    "bytes": 320000,
                    "notes": 4,
                    "sessions": 2,
                    "first_modified": "2025-01-01T00:00:00+00:00",
                    "last_modified": "2026-12-17T07:00:00+00:00",
                    "last_seen": "2026-12-17T07:00:00+00:00",
                },
            },
            old_epoch,
        )
    }

    bg_started = threading.Event()
    bg_release = threading.Event()
    bg_done = threading.Event()

    def _hold_bg() -> None:
        bg_started.set()
        bg_release.wait(timeout=5.0)

    fg_con = _FakePGConn(
        with_info=True,
        dbname=dbname,
        autocommit=True,
        persisted_cache=persisted_store,
        rollup_rows=_generic_rollup_rows(files=888),
    )
    bg_con = _FakePGConn(
        with_info=True,
        dbname=dbname,
        autocommit=False,
        persisted_cache=persisted_store,
        rollup_rows=_generic_rollup_rows(files=888),
        rollup_hook=_hold_bg,
    )

    @contextmanager
    def connect_bg():
        try:
            yield bg_con
        finally:
            bg_done.set()

    try:
        # Cold restart hits stale persisted snapshot: returns immediately with explicit stale+refreshing flags
        st_stale = fileindexer_stats(fg_con, cache_key=cache_key, refresh_connect=connect_bg)
        assert fg_con.rollup_calls == 0
        assert st_stale["files"] == 320
        assert st_stale["stale"] is True
        assert st_stale["refreshing"] is True
        assert st_stale["refresh_error"] is None
        assert st_stale["cached_at"] == datetime.fromtimestamp(old_epoch, tz=timezone.utc).isoformat()
        assert bg_started.wait(timeout=5.0), "background refresh did not start"

        # A second concurrent reader during background refresh also returns immediately without starting a second scan
        p_during = fileindexer_progress(fg_con, include_dagster=False, cache_key=cache_key, refresh_connect=connect_bg)
        assert fg_con.rollup_calls == 0
        assert p_during["stale"] is True
        assert p_during["refreshing"] is True

        bg_release.set()
        assert bg_done.wait(timeout=5.0), "background refresh did not finish"

        # Wait for in-memory cache update and verify persisted store + commit were updated
        st_fresh = st_stale
        for _ in range(50):
            st_fresh = fileindexer_stats(fg_con, cache_key=cache_key, refresh_connect=connect_bg)
            if st_fresh["files"] == 888 and st_fresh["stale"] is False:
                break
            time.sleep(0.01)
        assert st_fresh["files"] == 888
        assert st_fresh["stale"] is False
        assert st_fresh["refreshing"] is False
        assert st_fresh["refresh_error"] is None
        assert st_fresh["cached_at"] != st_stale["cached_at"]
        assert bg_con.rollup_calls == 1
        assert bg_con.cache_writes == 1
        assert bg_con.commits == 1
        assert persisted_store[FS_ROLLUP_CACHE_TABLE_KEY][0]["stats"]["files"] == 888
    finally:
        bg_release.set()
        invalidate_fileindexer_cache(cache_key)


def test_background_rollup_refresh_error_is_surfaced_and_respects_retry_cooldown() -> None:
    dbname = "persist_err_test_db"
    cache_key = f"localhost:5432/{dbname}"
    invalidate_fileindexer_cache(cache_key)
    old_epoch = round(time.time() - 3600.0, 3)
    persisted_store: dict[str, tuple[dict[str, Any], float]] = {
        FS_ROLLUP_CACHE_TABLE_KEY: (
            {
                "agg_rows": [],
                "stats": {
                    "folders": 10,
                    "files": 123,
                    "bytes": 456,
                    "notes": 1,
                    "sessions": 0,
                    "first_modified": None,
                    "last_modified": None,
                    "last_seen": None,
                },
            },
            old_epoch,
        )
    }

    bg_attempts = {"n": 0}
    bg_failed = threading.Event()

    def _boom() -> None:
        bg_attempts["n"] += 1
        raise RuntimeError("statement timeout exceeded")

    @contextmanager
    def failing_connect():
        try:
            yield _FakePGConn(
                with_info=True,
                dbname=dbname,
                persisted_cache=persisted_store,
                rollup_hook=_boom,
            )
        finally:
            bg_failed.set()

    fg_con = _FakePGConn(
        with_info=True,
        dbname=dbname,
        autocommit=True,
        persisted_cache=persisted_store,
        rollup_rows=_generic_rollup_rows(files=654),
    )

    try:
        r1 = fileindexer_stats(fg_con, cache_key=cache_key, refresh_connect=failing_connect)
        assert r1["files"] == 123
        assert r1["stale"] is True
        assert r1["refreshing"] is True
        assert bg_failed.wait(timeout=5.0)

        # Wait briefly for error state to be recorded after context exit
        r2 = r1
        for _ in range(50):
            r2 = fileindexer_stats(fg_con, cache_key=cache_key, refresh_connect=failing_connect)
            if r2["refresh_error"] is not None:
                break
            time.sleep(0.01)
        assert r2["files"] == 123
        assert r2["stale"] is True
        assert r2["refreshing"] is False
        assert "RuntimeError: statement timeout exceeded" in (r2["refresh_error"] or "")
        assert bg_attempts["n"] == 1  # retry cooldown prevents hammering DB on every request

        # Explicit refresh=True bypasses cooldown, recomputes, persists, and clears refresh_error
        r3 = fileindexer_stats(fg_con, refresh=True, cache_key=cache_key, refresh_connect=failing_connect)
        assert r3["files"] == 654
        assert r3["stale"] is False
        assert r3["refreshing"] is False
        assert r3["refresh_error"] is None
    finally:
        invalidate_fileindexer_cache(cache_key)


def test_readonly_and_missing_cache_table_skip_persistence_cleanly() -> None:
    dbname_ro = "readonly_persist_test_db"
    key_ro = f"localhost:5432/{dbname_ro}"
    dbname_missing = "no_cache_table_test_db"
    key_missing = f"localhost:5432/{dbname_missing}"
    invalidate_fileindexer_cache(key_ro)
    invalidate_fileindexer_cache(key_missing)

    try:
        # 1. Read-only connection computes without attempting INSERT into cache.ld_table_stats
        persisted_store: dict[str, tuple[dict[str, Any], float]] = {}
        ro_con = _FakePGConn(
            with_info=True,
            dbname=dbname_ro,
            read_only=True,
            persisted_cache=persisted_store,
            rollup_rows=_generic_rollup_rows(files=250),
        )
        st_ro = fileindexer_stats(ro_con, cache_key=key_ro)
        assert st_ro["files"] == 250
        assert ro_con.cache_writes == 0
        assert persisted_store == {}

        # 2. Generic DB without cache.ld_table_stats falls back cleanly to in-memory cache only
        plain_con = _FakePGConn(
            with_info=True,
            dbname=dbname_missing,
            persisted_cache=None,
            rollup_rows=_generic_rollup_rows(files=333),
        )
        st_plain = fileindexer_stats(plain_con, cache_key=key_missing)
        assert st_plain["files"] == 333
        assert plain_con.cache_reads == 0
        assert plain_con.cache_writes == 0
        assert st_plain["refresh_error"] is None
    finally:
        invalidate_fileindexer_cache(key_ro)
        invalidate_fileindexer_cache(key_missing)


def test_startup_warmup_uses_persisted_snapshot_without_cold_scan() -> None:
    dbname = "warm_persisted_route_db"
    cache_key = f"localhost:5432/{dbname}"
    invalidate_fileindexer_cache(cache_key)
    fresh_epoch = round(time.time() - 10.0, 3)
    persisted_store: dict[str, tuple[dict[str, Any], float]] = {
        FS_ROLLUP_CACHE_TABLE_KEY: (
            {
                "agg_rows": [
                    {
                        "root_host": "smb://nas.example.test",
                        "location_uri": "smb://nas.example.test/data",
                        "s1_share": "",
                        "nodes": 200,
                        "files": 150,
                        "bytes": 150000,
                        "last_updated": "2026-12-17T07:00:00+00:00",
                    }
                ],
                "stats": {
                    "folders": 50,
                    "files": 150,
                    "bytes": 150000,
                    "notes": 3,
                    "sessions": 1,
                    "first_modified": "2025-01-01T00:00:00+00:00",
                    "last_modified": "2026-12-17T07:00:00+00:00",
                    "last_seen": "2026-12-17T07:00:00+00:00",
                },
            },
            fresh_epoch,
        )
    }
    con = _FakePGConn(
        with_info=True,
        dbname=dbname,
        autocommit=True,
        persisted_cache=persisted_store,
        rollup_rows=_generic_rollup_rows(files=999),
    )

    @contextmanager
    def connect():
        yield con

    app = FastAPI()
    register_fileindexer_routes(app, connect, prefix="/api/fs/indexer")

    try:
        with TestClient(app) as tc:
            app.state.warm_fileindexer_progress()
            assert con.rollup_calls == 0
            assert con.cache_reads == 1

            r_prog = tc.get("/api/fs/indexer/progress", params={"include_dagster": "false"})
            assert r_prog.status_code == 200
            body = r_prog.json()
            assert body["stale"] is False
            assert body["refreshing"] is False
            assert body["cached_at"] is not None
            assert con.rollup_calls == 0

            r_stat = tc.get("/api/fs/indexer/stats")
            assert r_stat.status_code == 200
            assert r_stat.json()["files"] == 150
            assert con.rollup_calls == 0
    finally:
        invalidate_fileindexer_cache(cache_key)


def test_live_d26_rollup_plan_uses_hash_aggregate_and_endpoints_meet_latency_budget() -> None:
    import psycopg
    from psycopg.rows import dict_row

    dsn = _d26_dsn()
    invalidate_fileindexer_cache()

    with psycopg.connect(dsn, row_factory=dict_row) as con:
        con.read_only = True
        gucs_before = {
            k: con.execute(f"SHOW {k}").fetchone()[k]
            for k, _ in _FS_ROLLUP_PG_SETTINGS
        }

        # 1. Verify planner chooses HashAggregate (no external merge Sort spill!) with scoped planner hints
        plan_lines = [
            list(r.values())[0]
            for r in _exec_rows_with_pg_settings(
                con,
                """
                EXPLAIN
                WITH base AS (
                    SELECT split_part(uri, '/', 1) || '//' || split_part(uri, '/', 3) AS root_host,
                           loc_uri AS location_uri,
                           CASE WHEN starts_with(uri, 'smb://s1.karel.in/')
                                THEN split_part(substring(uri FROM 19), '/', 1)
                                ELSE '' END AS s1_share,
                           (uri <> '') AS has_uri,
                           (type <> ALL(%s::text[]) AND NOT coalesce((data->>'is_folder')::boolean, false)) AS is_file,
                           CASE WHEN (data->>'size') ~ '^[0-9]+$'
                                THEN (data->>'size')::bigint ELSE 0 END AS sz,
                           updated
                    FROM (
                        SELECT coalesce(meta->>'uri', '') AS uri,
                               coalesce(meta->>'location_uri', '') AS loc_uri,
                               type, data, updated
                        FROM ONLY fs.files
                        WHERE status IS DISTINCT FROM 'rejected'
                          AND (coalesce(flags, 0) & %s) = 0
                    ) s
                )
                SELECT root_host, location_uri, s1_share, has_uri,
                       count(*)::bigint AS nodes,
                       count(*) FILTER (WHERE is_file)::bigint AS files,
                       coalesce(sum(sz) FILTER (WHERE is_file), 0)::bigint AS bytes,
                       max(updated) AS last_updated
                FROM base
                GROUP BY 1, 2, 3, 4
                """,
                (list(FOLDER_TYPES), INACTIVE_MASK),
                _FS_ROLLUP_PG_SETTINGS,
            )
        ]
        plan_text = "\n".join(plan_lines)
        assert "HashAggregate" in plan_text, f"expected HashAggregate plan, got:\n{plan_text}"
        assert "Sort" not in plan_text, f"unexpected Sort in rollup plan:\n{plan_text}"

        # 2. Warm rollup once, then assert fast steady-state latency for progress & stats
        warm_seed = fileindexer_progress(con, include_dagster=False)
        assert warm_seed["s1"]["direct_files"] > 0
        assert len(warm_seed["locations"]) >= 5

        t0 = time.perf_counter()
        p_fast = fileindexer_progress(con, include_dagster=False)
        dt_no_dagster = time.perf_counter() - t0
        assert dt_no_dagster < 1.5, f"fileindexer_progress(include_dagster=False) took {dt_no_dagster:.3f}s (>=1.5s)"
        assert p_fast["s1"]["direct_files"] == warm_seed["s1"]["direct_files"]

        t0 = time.perf_counter()
        p_dagster = fileindexer_progress(con, include_dagster=True)
        dt_with_dagster = time.perf_counter() - t0
        assert dt_with_dagster < 2.5, f"fileindexer_progress(include_dagster=True) took {dt_with_dagster:.3f}s (>=2.5s)"
        assert "dagster" in p_dagster

        t0 = time.perf_counter()
        st = fileindexer_stats(con)
        dt_stats = time.perf_counter() - t0
        assert dt_stats < 0.5, f"fileindexer_stats() took {dt_stats:.3f}s (>=0.5s)"
        assert st["files"] > 100_000 and st["folders"] > 10_000

        # 3. Verify caller GUCs were cleanly restored
        gucs_after = {
            k: con.execute(f"SHOW {k}").fetchone()[k]
            for k, _ in _FS_ROLLUP_PG_SETTINGS
        }
        assert gucs_after == gucs_before
