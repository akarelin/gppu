"""AGENT-624: Fast single-command `statusline task` CLI primitives (`get`/`show`, `next`, `messages`, `entity`, `roadmap`).

Runs against the in-process HTTP stand-in for Linked Data (`ld` fixture) with isolated task state.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from statusline import task
from tests.test_statusline_hook import SID, UID, _isolate, ld  # noqa: F401  (fixtures)


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = 0
    try:
        task.main(list(argv))
    except SystemExit as exc:
        code = int(exc.code or 0)
    out, err = capsys.readouterr()
    return code, out, err


def test_task_get_and_show_alias_by_code_and_uuid(capsys, ld) -> None:
    wid = "00030101-a2b3-8d3a-8007-0f3cd5049926"
    ld.routes[("GET", "/pm/work/LD-609")] = {
        "work": {
            "id": wid,
            "code": "LD-609",
            "type": "task",
            "kind": "problem",
            "status": "active",
            "work_state": "active",
            "display_name": "Register LD tables, features, and pages as linked Named Entities",
            "path": "Linked Data > Linked Data Model & Conventions > Register LD tables, features, and pages as linked Named Entities",
            "assignee": "ld-dev",
            "assignee_type": "agent",
            "assignee_harness": "agy",
            "waiting_on": "tier2-deploy",
            "data": {
                "code": "LD-609",
                "priority": "high",
                "description": "Register canonical tables like fs.locations and Admin UI pages as Named Entities.",
            },
        },
        "entities": [
            {"id": "e1", "type": "component", "kind": "database_table", "title": "Locations (fs.locations)", "subtitle": "#fs-locations", "link_type": "references"},
            {"id": "a1", "type": "agent", "kind": "dev", "title": "LD Dev", "subtitle": "ld-dev", "link_type": "assignee"},
        ],
        "sessions": [
            {"session_id": SID, "uid": UID, "display_name": "agy:test-sess", "host": "trix", "stored_messages": 12, "changed_files_count": 3, "link_status": "active"},
        ],
        "files": [
            {"id": "f1", "rel_path": "CRAP/ld/api/architecture_catalog.py", "changed": True},
        ],
    }

    # Lowercase readable code normalizes to LD-609 and renders concise structured summary
    code, out, err = _run(capsys, "--api", ld.url, "get", "ld-609")
    assert (code, err) == (0, "")
    assert "LD-609  Register LD tables, features, and pages as linked Named Entities" in out
    assert "Path:        Linked Data > Linked Data Model & Conventions" in out
    assert "State:       active (active)  type=task/problem  priority=high" in out
    assert "Assignee:    ld-dev (agent/agy)" in out
    assert "Waiting on:  tier2-deploy" in out
    assert "Locations (fs.locations)" in out
    assert "LD Dev" not in out  # agent links omitted from Linked Entities section
    assert "agy:test-sess" in out
    assert "CRAP/ld/api/architecture_catalog.py" in out

    # Alias `show` + trailing `--json` flag works cleanly
    code2, out2, err2 = _run(capsys, "--api", ld.url, "show", "LD-609", "--json")
    assert (code2, err2) == (0, "")
    payload = json.loads(out2)
    assert payload["work"]["code"] == "LD-609" and payload["work"]["id"] == wid


def test_task_next_reads_pm_roadmap_and_falls_back_to_assignee_queue_for_dev_agents(capsys, monkeypatch, ld) -> None:
    ld.routes[("GET", "/pm/roadmap")] = {
        "agent": "ld-pm",
        "title": "LD PM Priority Roadmap",
        "confirmed_at": "2026-12-26",
        "north_star": "Zero brittle scripts; canonical d26 graph.",
        "has_persisted_roadmap": True,
        "tiers": [
            {"rank": 1, "tier": "P1", "label": "LD-609 Named Entities & AGENT-624 CLI", "status": "active", "work_codes": ["LD-609", "AGENT-624"]},
        ],
        "active_dev_queue": [
            {"id": "w1", "code": "AGENT-624", "title": "Persist PM priority roadmap", "work_state": "active", "priority": "high", "assignee": "ld-dev"},
            {"id": "w2", "code": "LD-609", "title": "Register LD tables", "work_state": "active", "priority": "high", "assignee": "ld-dev"},
        ],
    }

    code, out, err = _run(capsys, "--api", ld.url, "next", "--agent", "ld-pm")
    assert (code, err) == (0, "")
    assert "Next Priorities (ld-pm)" in out
    assert "P1 [active] LD-609 Named Entities & AGENT-624 CLI  (LD-609, AGENT-624)" in out
    assert "[active HIGH] AGENT-624: Persist PM priority roadmap @ld-dev" in out

    # Non-PM dev agent with empty roadmap queries its live assigned queue sorted by priority/state
    ld.routes[("GET", "/pm/roadmap")] = {
        "agent": "ld-dev",
        "has_persisted_roadmap": False,
        "tiers": [],
        "active_dev_queue": [],
    }
    ld.routes[("GET", "/pm/work")] = {
        "items": [
            {"id": "e1", "type": "epic", "code": "LD-1", "display_name": "Linked Data", "work_state": "active"},
            {"id": "w_low", "type": "task", "code": "LD-700", "display_name": "Low prio chore", "work_state": "planned", "priority": "low", "updated": "2026-12-26T20:00:00Z"},
            {"id": "w_hi", "type": "task", "code": "FIN-234", "display_name": "Fix impossible Finance transactions", "work_state": "active", "priority": "high", "waiting_on": "ld-dev", "updated": "2026-12-26T19:00:00Z"},
            {"id": "w_done", "type": "task", "code": "LD-602", "display_name": "Completed item", "work_state": "completed", "priority": "high"},
        ]
    }
    code2, out2, err2 = _run(capsys, "--api", ld.url, "next", "--agent", "ld-dev")
    assert (code2, err2) == (0, "")
    assert "Next Active Tasks (@ld-dev, top 2):" in out2
    assert out2.index("FIN-234") < out2.index("LD-700")
    assert "LD-602" not in out2 and "LD-1" not in out2

    # Auto-detects persistent agent from current harness env session when --agent omitted
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", UID)
    ld.routes[("GET", "/agents")] = {
        "items": [{"slug": "ld-dev", "harness": "agy", "status": "active", "enabled": True, "active_session_uid": UID, "active_session_id": SID}]
    }
    code3, out3, err3 = _run(capsys, "--api", ld.url, "next", "--json")
    assert (code3, err3) == (0, "")
    j3 = json.loads(out3)
    assert j3["agent"] == "ld-dev" and j3["source"] == "assignee_queue"
    assert [x["code"] for x in j3["queue"]] == ["FIN-234", "LD-700"]


def test_task_messages_resolves_session_and_fetches_recent_tail(tmp_path, capsys, monkeypatch, ld) -> None:
    ld.routes[("GET", f"/pm/sessions/{UID}/files")] = {"session": {"id": SID, "uid": UID, "harness": "agy"}}
    ld.routes[("GET", f"/pm/sessions/{SID}/files")] = {"session": {"id": SID, "uid": UID, "harness": "agy"}}
    ld.routes[("GET", f"/sessions/{SID}")] = {"session": {"id": SID, "uid": UID, "harness": "agy"}}

    all_msgs = [
        {
            "id": f"20020101-0000-8000-8000-{i:012d}",
            "kind": "user" if i % 2 == 0 else "assistant",
            "ts": f"2026-12-26T20:{i:02d}:00+00:00",
            "data": {"role": "user" if i % 2 == 0 else "assistant", "content": f"Message number {i}"},
        }
        for i in range(1, 11)
    ]

    # Stand-in route matching `/sessions/{SID}/messages` handles offset/limit dynamically via monkeypatch on api_call
    orig_api_call = task.api_call
    seen_msg_paths: list[str] = []

    def fake_api_call(api: str, method: str, path: str, body=None, *, timeout=task.TIMEOUT):
        if path.startswith(f"/sessions/{SID}/messages"):
            seen_msg_paths.append(path)
            from urllib.parse import parse_qs, urlsplit
            qs = parse_qs(urlsplit(path).query)
            lim = int(qs.get("limit", ["20"])[0])
            off = int(qs.get("offset", ["0"])[0])
            return {"total": len(all_msgs), "limit": lim, "offset": off, "kind_counts": {"user": 5, "assistant": 5}, "items": all_msgs[off:off + lim]}
        return orig_api_call(api, method, path, body, timeout=timeout)

    monkeypatch.setattr(task, "api_call", fake_api_call)

    # 1. Explicit harness UID resolves to d26 SID and fetches the LAST 3 messages (offset 7 -> msgs 8, 9, 10)
    code, out, err = _run(capsys, "--api", ld.url, "messages", "--session", UID, "--limit", "3")
    assert (code, err) == (0, "")
    assert "showing 3 of 10 messages (offset 7)" in out
    assert "Message number 8" in out and "Message number 10" in out
    assert "Message number 1\n" not in out and "Message number 7\n" not in out
    assert any("offset=7" in p for p in seen_msg_paths)

    # 2. --from-start reads from offset 0 without second tail fetch
    seen_msg_paths.clear()
    code2, out2, err2 = _run(capsys, "--api", ld.url, "messages", "--session", UID, "--limit", "2", "--from-start", "--json")
    assert (code2, err2) == (0, "")
    j2 = json.loads(out2)
    assert j2["offset"] == 0 and [m["data"]["content"] for m in j2["items"]] == ["Message number 1", "Message number 2"]
    assert len(seen_msg_paths) == 1

    # 3. Auto-detection from task_state.json CWD when neither --session nor harness env is set
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "task_state.json").write_text(
        json.dumps({"sessions": {UID: {"session_id": SID, "cwd": os.getcwd(), "updated_at": "2026-12-26T20:10:00+00:00"}}}),
        encoding="utf-8",
    )
    code3, out3, err3 = _run(capsys, "--api", ld.url, "messages", "--limit", "2")
    assert (code3, err3) == (0, "")
    assert "Message number 9" in out3 and "Message number 10" in out3


def test_task_entity_lookup_by_query_and_uuid_shows_linked_tasks_and_pages(capsys, ld) -> None:
    eid = "00020101-a2b3-8f99-8000-000000000001"
    eid2 = "00020101-a2b3-8f99-8000-000000000002"
    ld.routes[("GET", "/named-entities")] = {
        "total": 2,
        "items": [
            {
                "id": eid,
                "type": "component",
                "kind": "database_table",
                "status": "active",
                "title": "Locations (fs.locations)",
                "slug": "table-fs-locations",
                "table_name": "fs.locations",
                "permalink": "#fs-locations",
                "aliases": ["fs.locations", "Locations"],
                "named_entity_category": "own_products_and_features",
            },
            {
                "id": eid2,
                "type": "component",
                "kind": "ui_page",
                "status": "active",
                "title": "Locations page",
                "route": "#fs-locations",
            },
        ],
    }
    ld.routes[("GET", f"/named-entities/{eid}")] = {
        "entity": {
            "id": eid,
            "type": "component",
            "kind": "database_table",
            "status": "active",
            "title": "Locations (fs.locations)",
            "slug": "table-fs-locations",
            "table_name": "fs.locations",
            "permalink": "#fs-locations",
            "aliases": ["fs.locations", "Locations"],
            "named_entity_category": "own_products_and_features",
            "description": "Canonical registry of indexed storage locations in d26.fs.",
        },
        "work_items": [
            {"id": "w609", "code": "LD-609", "type": "task", "kind": "problem", "work_state": "active", "title": "Register LD tables", "assignee": "ld-dev"},
            {"id": "w35", "code": "LD-35", "type": "task", "kind": "feature", "work_state": "active", "title": "Index every location", "assignee": "ld-dev"},
        ],
        "work_groups": {"bugs": [], "tasks": []},
        "relations": [
            {"record_id": eid2, "record_type": "component", "record_kind": "ui_page", "title": "Locations page", "ui_route": "#fs-locations", "link_type": "uses"},
        ],
        "associated_groups": [],
        "specifications": [],
    }

    code, out, err = _run(capsys, "--api", ld.url, "entity", "fs.locations")
    assert (code, err) == (0, "")
    assert "Locations (fs.locations)  [component/database_table | active]" in out
    assert "Table:       fs.locations" in out
    assert "Route:       #fs-locations" in out
    assert "[active | problem] LD-609: Register LD tables @ld-dev" in out
    assert "[active | feature] LD-35: Index every location @ld-dev" in out
    assert "(uses) [component/ui_page] Locations page  [#fs-locations]" in out
    assert "Other Matches (1):" in out

    # Direct UUID lookup hits `/named-entities/{id}` directly without list search
    ld.calls.clear()
    code2, out2, err2 = _run(capsys, "--api", ld.url, "entity", eid, "--json")
    assert (code2, err2) == (0, "")
    j2 = json.loads(out2)
    assert j2["entity"]["table_name"] == "fs.locations"
    assert [w["code"] for w in j2["work_items"]] == ["LD-609", "LD-35"]
    assert [p for m, p, _ in ld.calls] == [f"/named-entities/{eid}"]


def test_task_roadmap_command_remains_intact(capsys, ld) -> None:
    ld.routes[("GET", "/pm/roadmap")] = {
        "agent": "ld-pm",
        "context_markdown": "Persisted PM Priority Roadmap (`ld-pm`):\n- P1: LD-609",
    }
    code, out, err = _run(capsys, "--api", ld.url, "roadmap", "--agent", "ld-pm")
    assert (code, err) == (0, "")
    assert "Persisted PM Priority Roadmap (`ld-pm`)" in out


def test_task_roadmap_set_tier_and_next_omit_null_or_literal_none_north_star(capsys, ld) -> None:
    ld.routes[("GET", "/pm/roadmap")] = {
        "agent": "ld-pm",
        "title": "LD PM Priority Roadmap",
        "confirmed_at": "2026-12-26",
        "north_star": None,
        "has_persisted_roadmap": True,
        "tiers": [{"rank": 1, "tier": "P1", "label": "Foundation", "status": "active", "work_ids": [], "unresolved_refs": []}],
        "active_dev_queue": [],
    }
    ld.routes[("PUT", "/pm/roadmap")] = {
        "agent": "ld-pm",
        "north_star": None,
        "context_markdown": "Persisted PM Priority Roadmap (`ld-pm`):\n- P1: Foundation",
    }
    code, out, err = _run(capsys, "--api", ld.url, "roadmap", "--agent", "ld-pm", "--set-tier", "2", "--label", "Money")
    assert (code, err) == (0, "")
    put_calls = [(m, p, b) for m, p, b in ld.calls if m == "PUT"]
    assert len(put_calls) == 1
    assert "north_star" not in put_calls[0][2]

    # `task next` must omit North Star line when null OR legacy literal "None"
    for ns_val in (None, "", "None", "null"):
        ld.routes[("GET", "/pm/roadmap")]["north_star"] = ns_val
        code2, out2, err2 = _run(capsys, "--api", ld.url, "next", "--agent", "ld-pm")
        assert (code2, err2) == (0, "")
        assert "North Star:" not in out2
