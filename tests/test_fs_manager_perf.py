"""Performance, planner, and SWR cache regression tests for `gppu.fs.manager`."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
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
        elif low in ("begin read only", "rollback"):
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
        rollup_rows: list[dict[str, Any]] | None = None,
        rollup_hook: Any = None,
    ) -> None:
        if with_info:
            self.info = _FakeInfo(dbname=dbname)
        self.autocommit = autocommit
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
