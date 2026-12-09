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


def test_session_manager_api_and_client_end_to_end_over_d26() -> None:
    dsn = _d26_dsn()
    app = build_session_manager_app(dsn)
    token = f"pytest-sm-{uuid.uuid4().hex[:10]}"
    uid_sess = str(uuid.uuid4())
    sid = str(ShardUUID.create(0x2001))
    mid1 = str(ShardUUID.create(0x2002))
    mid2 = str(ShardUUID.create(0x2002))
    epic_id = str(ShardUUID.create(0x0003))
    proj_id = str(ShardUUID.create(0x0003))
    task_id = str(ShardUUID.create(0x0003))
    task2_id = str(ShardUUID.create(0x0003))
    prop_link_id = str(ShardUUID.create(0x2010))
    created_link_ids: list[str] = [prop_link_id]

    now = datetime.now(UTC)
    span_lit = f"[{now.isoformat()},{now.isoformat()}]"

    with psycopg.connect(dsn, row_factory=dict_row) as con:
        con.execute(
            "INSERT INTO ld.work (id, type, status, flags, parent_id, data, meta) VALUES (%s::uuid, 'epic', 'active', 0, NULL, '{}'::jsonb, %s::jsonb)",
            (epic_id, json.dumps({"display_name": f"{token}-Epic"})),
        )
        con.execute(
            "INSERT INTO ld.work (id, type, status, flags, parent_id, data, meta) VALUES (%s::uuid, 'project', 'active', 0, %s::uuid, '{}'::jsonb, %s::jsonb)",
            (proj_id, epic_id, json.dumps({"display_name": f"{token}-Proj"})),
        )
        con.execute(
            "INSERT INTO ld.work (id, type, status, flags, parent_id, data, meta) VALUES (%s::uuid, 'task', 'active', 0, %s::uuid, '{}'::jsonb, %s::jsonb)",
            (task_id, proj_id, json.dumps({"display_name": f"{token}-Task1"})),
        )
        con.execute(
            "INSERT INTO ld.work (id, type, status, flags, parent_id, data, meta) VALUES (%s::uuid, 'task', 'active', 0, %s::uuid, '{}'::jsonb, %s::jsonb)",
            (task2_id, proj_id, json.dumps({"display_name": f"{token}-Task2"})),
        )
        con.execute(
            """
            INSERT INTO sessions.sessions (id, type, kind, status, flags, span, data, meta)
            VALUES (%s::uuid, 'session', 'cc', 'active', 0, %s::tstzrange, %s::jsonb, %s::jsonb)
            """,
            (
                sid,
                span_lit,
                json.dumps({"host": "alex-pc", "cwd": r"D:\Dev\RAN", "title": f"{token}-Session", "turns": 4, "messages": 2}),
                json.dumps({"uid": uid_sess, "harness": "cc", "display_name": f"{token}-Session"}),
            ),
        )
        con.execute(
            """
            INSERT INTO sessions.messages (id, type, kind, status, flags, parent_id, span, data, meta)
            VALUES (%s::uuid, 'message', 'user', 'active', 0, %s::uuid, %s::tstzrange, %s::jsonb, %s::jsonb),
                   (%s::uuid, 'message', 'assistant', 'active', 0, %s::uuid, %s::tstzrange, %s::jsonb, %s::jsonb)
            """,
            (
                mid1, sid, span_lit, json.dumps({"text": f"hello {token}"}), json.dumps({"uid": f"{token}-m1", "line": 1, "display_name": f"hello {token}"}),
                mid2, sid, span_lit, json.dumps({"text": "reply"}), json.dumps({"uid": f"{token}-m2", "line": 2, "display_name": "reply"}),
            ),
        )
        con.execute(
            """
            INSERT INTO sessions.links (id, type, status, flags, from_id, to_id, data, meta)
            VALUES (%s::uuid, 'link', 'new', %s, %s::uuid, %s::uuid, %s::jsonb, %s::jsonb)
            """,
            (
                prop_link_id,
                int(Flags.HIDDEN),
                sid,
                task_id,
                json.dumps({"conclusion": "matched folder"}),
                json.dumps({"evidence": f"evidence {token}", "generated": {"by": "pytest", "confidence": 0.91}}),
            ),
        )
        con.commit()

    try:
        with TestClient(app) as tc:
            cli = D26SessionManagerClient("http://testserver", client=tc)

            # 1. List sessions filtered by q (session title AND linked work title)
            listed = cli.list_sessions_with_work(q=token, limit=50)
            assert listed["total"] == 1
            item = listed["items"][0]
            assert item["id"] == sid
            assert item["uid"] == uid_sess
            assert item["project_name"] == f"{token}-Proj"
            assert item["task_name"] == f"{token}-Task1"
            assert item["work_label"] == f"{token}-Proj / {token}-Task1"
            assert item["proposed_links"] == 1
            assert item["approved_links"] == 0

            # Search by work item title matches direct task AND ancestor project / epic titles
            by_work = cli.list_sessions_with_work(q=f"{token}-Task1", linked_only=True, limit=10)
            assert by_work["total"] == 1 and by_work["items"][0]["id"] == sid
            by_proj = cli.list_sessions_with_work(q=f"{token}-Proj", linked_only=True, limit=10)
            assert by_proj["total"] == 1 and by_proj["items"][0]["id"] == sid
            by_epic = cli.list_sessions_with_work(q=f"{token}-Epic", linked_only=True, limit=10)
            assert by_epic["total"] == 1 and by_epic["items"][0]["id"] == sid

            # Harness alias normalization ('claude' -> 'cc') and 'unknown' filter + case-deduplicated hosts
            by_alias = cli.list_sessions_with_work(q=token, harness="claude", limit=10)
            assert by_alias["total"] == 1 and by_alias["items"][0]["id"] == sid
            all_facets = cli.list_sessions_with_work(limit=1)
            hosts_lower = [h.casefold() for h in all_facets["hosts"]]
            assert len(hosts_lower) == len(set(hosts_lower)), f"duplicate host casings: {all_facets['hosts']}"
            if "unknown" in all_facets["harnesses"]:
                unk = cli.list_sessions_with_work(harness="unknown", limit=1)
                assert unk["total"] > 0

            # 2. Session messages pagination + kind filter
            msgs = cli.session_messages(sid, kind="user")
            assert msgs["total"] == 1
            assert msgs["kind_counts"] == {"user": 1, "assistant": 1}
            assert msgs["items"][0]["title"] == f"hello {token}"

            # 3. Work-by-UID lookup
            wbu = cli.work_by_uid()
            assert uid_sess.lower() in wbu
            assert wbu[uid_sess.lower()]["work_label"] == f"{token}-Proj / {token}-Task1"

            # 4. Pending proposals list (true total > limit + offset pagination) & approve ruling
            props_small = cli.list_proposals(limit=2, offset=0)
            props_next = cli.list_proposals(limit=2, offset=1)
            assert props_small["total"] >= len(props_small["items"])
            if props_small["total"] > 2:
                assert len(props_small["items"]) == 2
                assert props_small["total"] == props_next["total"]
                assert props_small["items"][1]["link_id"] == props_next["items"][0]["link_id"]
            props = cli.list_proposals(limit=200)
            ours = [p for p in props["items"] if p["link_id"] == prop_link_id]
            assert len(ours) == 1
            assert ours[0]["confidence"] == 0.91

            ruled = cli.rule_proposal(prop_link_id, "approve", why="looks right")
            assert ruled["status"] == "active"
            assert (int(ruled["flags"]) & (int(Flags.DELETED) | int(Flags.HIDDEN))) == 0

            # Proposal is no longer pending
            props_after = cli.list_proposals(limit=200)
            assert not any(p["link_id"] == prop_link_id for p in props_after["items"])

            # 5. Work choices & linking to second task (and re-approving idempotently)
            wc = cli.work_choices(uid_sess)
            assert wc["session_id"] == sid
            assert wc["choices"][0]["id"] == task_id and wc["choices"][0]["status"] == "linked:active"

            linked2 = cli.link_session(sid, task2_id, why="manual link")
            created_link_ids.append(linked2["id"])
            assert linked2["status"] == "active"
            assert linked2["from_id"] == sid and linked2["to_id"] == task2_id

            # Reject the second link
            rej = cli.rule_proposal(linked2["id"], "reject", why="wrong task")
            assert rej["status"] == "rejected"
            assert (int(rej["flags"]) & int(Flags.DELETED)) != 0

            # Edge case: existing meta.verified stored as a JSON object (not array) must preserve prior object when appended
            with psycopg.connect(dsn, autocommit=True) as con:
                con.execute(
                    "UPDATE ONLY sessions.links SET meta = %s::jsonb WHERE id = %s::uuid",
                    (json.dumps({"verified": {"by": "legacy", "state": "approved"}}), linked2["id"]),
                )
            re_approved = cli.link_session(sid, task2_id, why="preserve legacy object")
            assert re_approved["status"] == "active"
            with psycopg.connect(dsn, row_factory=dict_row) as con:
                vrow = con.execute("SELECT meta->'verified' AS v FROM ONLY sessions.links WHERE id = %s::uuid", (linked2["id"],)).fetchone()
            assert isinstance(vrow["v"], list) and len(vrow["v"]) == 2 and vrow["v"][0]["by"] == "legacy"

            # Pagination edge case: limit & offset
            page0 = cli.list_sessions_with_work(limit=2, offset=0)
            page1 = cli.list_sessions_with_work(limit=2, offset=1)
            assert len(page0["items"]) == 2 and len(page1["items"]) == 2
            assert page0["items"][1]["id"] == page1["items"][0]["id"]

            # 6. Archive & unarchive session (restores prior non-archived status: 'active' and 'completed')
            arc = cli.archive_session(sid, archived=True, why="done")
            assert arc["status"] == "archived"
            assert (int(arc["flags"]) & int(Flags.ARCHIVED)) != 0
            assert cli.list_sessions_with_work(q=token, status="active")["total"] == 0
            assert cli.list_sessions_with_work(q=token, status="archived")["total"] == 1

            unarc = cli.archive_session(sid, archived=False, why="reopened")
            assert unarc["status"] == "active"
            assert (int(unarc["flags"]) & int(Flags.ARCHIVED)) == 0
            assert cli.list_sessions_with_work(q=token, status="active")["total"] == 1

            with psycopg.connect(dsn, autocommit=True) as con:
                con.execute("UPDATE ONLY sessions.sessions SET status = 'completed' WHERE id = %s::uuid", (sid,))
            arc2 = cli.archive_session(sid, archived=True, why="archive completed")
            assert arc2["status"] == "archived"
            unarc2 = cli.archive_session(sid, archived=False, why="restore completed")
            assert unarc2["status"] == "completed"

            # 7. Error paths: malformed UUID -> 422, nonexistent ID -> 404, bad decision -> 422
            assert tc.get("/api/sessions/manager/sessions/not-a-uuid/messages").status_code == 422
            assert tc.get(f"/api/sessions/manager/sessions/{uuid.uuid4()}/messages").status_code == 404
            assert tc.post("/api/sessions/manager/link", json={"session_id": "bad", "work_id": task_id}).status_code == 422
            assert tc.post("/api/sessions/manager/link", json={"session_id": str(uuid.uuid4()), "work_id": task_id}).status_code == 404
            assert tc.post(f"/api/sessions/manager/proposals/{prop_link_id}/rule", json={"decision": "maybe"}).status_code == 422
            assert tc.post(f"/api/sessions/manager/proposals/{uuid.uuid4()}/rule", json={"decision": "approve"}).status_code == 404
            assert tc.post(f"/api/sessions/manager/sessions/{uuid.uuid4()}/archive", json={"archived": True}).status_code == 404
    finally:
        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute("DELETE FROM ONLY sessions.links WHERE from_id = %s::uuid", (sid,))
            con.execute("DELETE FROM ONLY sessions.messages WHERE parent_id = %s::uuid", (sid,))
            con.execute("DELETE FROM ONLY sessions.sessions WHERE id = %s::uuid", (sid,))
            con.execute("DELETE FROM ONLY ld.work WHERE id = ANY(%s::uuid[])", ([task_id, task2_id, proj_id, epic_id],))
