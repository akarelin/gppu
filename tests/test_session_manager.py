"""Tests for `gppu.sessions.manager` (unit + FastAPI TestClient + `D26SessionManagerClient` over Postgres `d26`)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from gppu import Flags, ShardUUID, glob
from gppu.sessions.manager import (
    DEFAULT_D26_API_URL,
    D26SessionManagerClient,
    archive_session,
    build_session_manager_app,
    format_work_label,
    link_session_to_work,
    list_pending_session_proposals,
    list_session_messages,
    list_sessions_with_work,
    list_work_choices_for_session,
    load_work_by_uid,
    rule_session_link,
    work_ancestry,
)


def test_session_client_prefix_normalization_for_ld_v1_and_d26() -> None:
    assert DEFAULT_D26_API_URL == "https://api.karel.in/ld/v1"

    cli_ld = D26SessionManagerClient("https://api.karel.in/ld/v1")
    assert cli_ld._origin == "https://api.karel.in"
    assert cli_ld.prefix == "/ld/v1/sessions/manager"

    cli_bare_api = D26SessionManagerClient("https://api.karel.in")
    assert cli_bare_api._origin == "https://api.karel.in"
    assert cli_bare_api.prefix == "/ld/v1/sessions/manager"

    cli_d26 = D26SessionManagerClient("https://d26.karel.in")
    assert cli_d26._origin == "https://d26.karel.in"
    assert cli_d26.prefix == "/api/sessions/manager"

    from fastapi import FastAPI
    app = FastAPI()

    @app.get("/ld/v1/sessions/manager/work-by-uid")
    def ld_wbu():
        return {"items": {"u1": {"route": "ld_v1"}}}

    @app.get("/api/sessions/manager/work-by-uid")
    def api_wbu():
        return {"items": {"u1": {"route": "api"}}}

    with TestClient(app) as tc:
        assert D26SessionManagerClient("https://api.karel.in/ld/v1", client=tc).work_by_uid()["u1"]["route"] == "ld_v1"
        assert D26SessionManagerClient("https://d26.karel.in", client=tc).work_by_uid()["u1"]["route"] == "api"


def _d26_dsn() -> str:
    try:
        dsn = glob("connections/postgres/pg/databases/d26/uri")
    except Exception:
        dsn = None
    if not dsn:
        pytest.skip("d26 Postgres URI not configured in this environment")
    return str(dsn)


def test_work_ancestry_and_format_label_edge_cases() -> None:
    work_map = {
        "e1": {"id": "e1", "type": "epic", "parent_id": None, "name": "Ops"},
        "p1": {"id": "p1", "type": "project", "parent_id": "e1", "name": "RAN"},
        "t1": {"id": "t1", "type": "task", "parent_id": "p1", "name": "SessionManager"},
        "cyc_a": {"id": "cyc_a", "type": "project", "parent_id": "cyc_b", "name": "CycleA"},
        "cyc_b": {"id": "cyc_b", "type": "task", "parent_id": "cyc_a", "name": "CycleB"},
    }
    anc = work_ancestry(work_map, "t1")
    assert anc["epic_id"] == "e1"
    assert anc["project_id"] == "p1"
    assert anc["task_id"] == "t1"
    assert anc["work_chain"] == "Ops > RAN > SessionManager"
    assert format_work_label(epic_name="Ops", project_name="RAN", task_name="SessionManager") == "RAN / SessionManager"
    assert format_work_label(epic_name="Ops", project_name="RAN", task_name="RAN") == "RAN"
    assert format_work_label(epic_name="Ops") == "Ops"
    assert format_work_label() == ""

    # Missing / empty work_id
    empty = work_ancestry(work_map, None)
    assert empty["work_chain"] == "" and empty["task_id"] is None
    assert work_ancestry(work_map, "missing")["work_chain"] == ""

    # Cyclic parent_id must terminate cleanly
    cyc = work_ancestry(work_map, "cyc_b")
    assert cyc["project_name"] == "CycleA"
    assert cyc["task_name"] == "CycleB"


def test_session_manager_ld_041_flags_and_status_offline() -> None:
    """Offline unit test (no live DB) verifying LD 0.4.1 masks, status='new' proposals, and 1:1 status<->flag coupling."""
    from gppu.core import INACTIVE, STATUS_FLAGS_MASK
    from gppu.sessions.manager import (
        CLEAR_STATUS_MASK,
        INACTIVE_MASK,
        load_session_work_links,
        load_work_by_uid,
    )

    assert INACTIVE_MASK == int(INACTIVE) == 20
    assert CLEAR_STATUS_MASK == ~int(STATUS_FLAGS_MASK)

    calls: list[tuple[str, tuple]] = []
    responses: list[list[dict]] = []

    class _FakeCursor:
        description: list[tuple[str]] = []
        def __init__(self): self._rows: list[dict] = []
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, sql, params=()):
            calls.append((sql, tuple(params)))
            self._rows = responses.pop(0) if responses else []
        def fetchall(self): return list(self._rows)
        def fetchone(self): return self._rows[0] if self._rows else None

    class _FakeConn:
        def cursor(self): return _FakeCursor()

    con = _FakeConn()
    sid = str(ShardUUID.create(0x2001))
    wid = str(ShardUUID.create(0x0003))
    lid = str(ShardUUID.create(0x2010))

    # 1. Operational link lookups exclude INACTIVE (20 = DELETED | ARCHIVED), NOT hidden (8)
    load_session_work_links(con, [sid])
    assert calls[-1][1] == ([sid], 20)
    load_work_by_uid(con)
    assert calls[-1][1] == (20, int(Flags.DELETED))

    # 2. Pending proposals query strictly `status = 'new'` (never non-spec 'proposed') with INACTIVE (20)
    responses.extend([[], [{"c": 0}], []])
    list_pending_session_proposals(con)
    assert "'proposed'" not in calls[-1][0]
    assert "l.status = 'new'" in calls[-1][0]
    assert calls[-1][1][:2] == (20, int(Flags.DELETED))

    # 3. link_session_to_work clears all STATUS_FLAGS_MASK bits (deleted | hidden | archived)
    responses.extend([[{"id": sid}], [{"id": wid}], [{"id": lid, "status": "active", "flags": 0, "from_id": sid, "to_id": wid}]])
    link_session_to_work(con, sid, wid)
    assert calls[-1][1][4] == ~int(Flags.DELETED | Flags.HIDDEN | Flags.ARCHIVED)

    # 4. rule_session_link clears all STATUS_FLAGS_MASK bits before setting active (0) or rejected (DELETED)
    responses.append([{"id": lid, "status": "active", "flags": 0, "from_id": sid, "to_id": wid}])
    rule_session_link(con, lid, decision="approve")
    assert calls[-1][1][0] == "active" and calls[-1][1][1] == CLEAR_STATUS_MASK

    responses.append([{"id": lid, "status": "rejected", "flags": int(Flags.DELETED), "from_id": sid, "to_id": wid}])
    rule_session_link(con, lid, decision="reject")
    assert calls[-1][1][0] == "rejected" and calls[-1][1][1] == CLEAR_STATUS_MASK and calls[-1][1][2] == int(Flags.DELETED)

    # 5. archive_session couples status<->flags 1:1 and never restores legacy non-spec statuses like 'completed'
    responses.extend([
        [{"id": sid, "status": "new", "prev_status": None}],
        [{"id": sid, "status": "archived", "flags": int(Flags.ARCHIVED)}],
    ])
    archive_session(con, sid, archived=True)
    assert calls[-1][1][:3] == ("archived", CLEAR_STATUS_MASK, int(Flags.ARCHIVED))
    assert calls[-1][1][6] == '"new"'

    responses.extend([
        [{"id": sid, "status": "archived", "prev_status": "new"}],
        [{"id": sid, "status": "new", "flags": int(Flags.HIDDEN)}],
    ])
    archive_session(con, sid, archived=False)
    assert calls[-1][1][:3] == ("new", CLEAR_STATUS_MASK, int(Flags.HIDDEN))

    responses.extend([
        [{"id": sid, "status": "archived", "prev_status": "completed"}],
        [{"id": sid, "status": "active", "flags": 0}],
    ])
    archive_session(con, sid, archived=False)
    assert calls[-1][1][:3] == ("active", CLEAR_STATUS_MASK, 0)


def test_session_manager_api_and_client_readonly_over_d26() -> None:
    """Strictly read-only checks against configured Postgres plus offline error-path verification (never writes rows)."""
    dsn = _d26_dsn()
    app = build_session_manager_app(dsn)

    # Confirm the read-only guard prevents accidental writes during pytest runs.
    with psycopg.connect(dsn, row_factory=dict_row) as con:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            con.execute("CREATE TEMP TABLE _gppu_ro_probe (id int)")

    with TestClient(app) as tc:
        cli = D26SessionManagerClient("http://testserver", client=tc)

        # 1. List sessions + case-deduplicated hosts + pagination
        all_facets = cli.list_sessions_with_work(limit=2, offset=0)
        assert all_facets["total"] >= len(all_facets["items"])
        hosts_lower = [h.casefold() for h in all_facets["hosts"]]
        assert len(hosts_lower) == len(set(hosts_lower)), f"duplicate host casings: {all_facets['hosts']}"
        if len(all_facets["items"]) == 2:
            page1 = cli.list_sessions_with_work(limit=2, offset=1)
            assert page1["items"][0]["id"] == all_facets["items"][1]["id"]
            first_sid = all_facets["items"][0]["id"]
            msgs = cli.session_messages(first_sid, limit=5)
            assert msgs["total"] >= len(msgs["items"])

        # 2. Pending proposals read-only pagination
        props_small = cli.list_proposals(limit=2, offset=0)
        assert props_small["total"] >= len(props_small["items"])
        if props_small["total"] > 2:
            props_next = cli.list_proposals(limit=2, offset=1)
            assert len(props_small["items"]) == 2
            assert props_small["total"] == props_next["total"]
            assert props_small["items"][1]["link_id"] == props_next["items"][0]["link_id"]

        # 3. Error paths (validation / 404 without mutating state)
        assert tc.get("/api/sessions/manager/sessions/not-a-uuid/messages").status_code == 422
        assert tc.get(f"/api/sessions/manager/sessions/{uuid.uuid4()}/messages").status_code == 404
        assert tc.post("/api/sessions/manager/link", json={"session_id": "bad", "work_id": str(uuid.uuid4())}).status_code == 422
        assert tc.post(f"/api/sessions/manager/proposals/{uuid.uuid4()}/rule", json={"decision": "maybe"}).status_code == 422
        assert tc.post(f"/api/sessions/manager/sessions/{uuid.uuid4()}/archive", json={"archived": True}).status_code == 404
