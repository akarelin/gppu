"""`statusline task`: the ld-task commands against a local stand-in for d26, and the task_state.json they share."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from statusline import ld_task, task
from tests.test_statusline_hook import SID, UID, _isolate, ld  # noqa: F401  (fixtures)

WORK = {"id": "w1", "display_name": "Fix UI", "path": "Alpha > Tracker > Fix UI", "work_state": "active", "kind": "problem",
        "assignee": "dev-agent", "assignee_type": "agent"}


def _d26(ld, *, work_items=None):
    ld.routes[("GET", f"/pm/sessions/{UID}/files")] = {"session": {"id": SID, "uid": UID, "harness": "cc"}}
    ld.routes[("GET", f"/sessions/{SID}")] = {"session": {"id": SID, "uid": UID, "harness": "cc"}}
    ld.routes[("GET", "/agents")] = {"items": []}
    ld.routes[("GET", "/pm/work/w1")] = {"work": WORK}
    ld.routes[("GET", "/pm/work/w2")] = {"work": {**WORK, "id": "w2", "display_name": "Next", "path": "Alpha > Next", "kind": "feature"}}
    ld.routes[("PATCH", "/pm/work/")] = lambda body: {"work": {"work_state": body.get("work_state")}}
    ld.routes[("PATCH", f"/pm/sessions/{SID}/current-work")] = {"ok": True}
    ld.routes[("POST", "/pm/links")] = {"id": "l1"}
    ld.routes[("GET", f"/pm/sessions/{SID}/files")] = {"work_items": work_items or [
        {"work_id": "w1", "work_title": "Fix UI", "work_path": WORK["path"], "work_state": "active", "work_kind": "problem", "link_status": "active"},
    ]}


def _task(capsys, *argv: str) -> tuple[int, str, str]:
    code = 0
    try:
        task.main(list(argv))
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, out, err


def _entry(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "state" / "task_state.json").read_text(encoding="utf-8"))["sessions"][UID]


def _seed(tmp_path: Path, entry: dict) -> None:
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "task_state.json").write_text(json.dumps({"sessions": {UID: entry}}), encoding="utf-8")


def test_register_links_work_keeps_named_assignee_and_binds_current_work(tmp_path, capsys, monkeypatch, ld):
    _d26(ld)
    monkeypatch.setattr(ld_task, "_fetch_work_detail", lambda _wid, timeout=0.6: {})
    code, out, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--work", "w1", "--who", "agent/claude")

    assert (code, err) == (0, "")
    res = json.loads(out)
    assert res["session_id"] == SID and res["current_work_id"] == "w1"
    patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w1")
    assert patch["work_state"] == "active" and "assignee" not in patch  # .. the named agent stays on the task
    link = next(b for m, p, b in ld.calls if p == "/pm/links")
    assert (link["from_id"], link["to_id"]) == (SID, "w1")
    current = [b for m, p, b in ld.calls if m == "PATCH" and p == f"/pm/sessions/{SID}/current-work"]
    assert current == [{"work_id": "w1", "who": "agent/claude"}]  # .. d26 keeps the current task, as on switch
    entry = _entry(tmp_path)
    assert entry["active_work_id"] == "w1" and entry["active_work_ids"] == ["w1"] and entry["ignored"] is False
    assert entry["current_work"]["path"] == WORK["path"] and [t["id"] for t in entry["tasks"]] == ["w1"]
    assert ld_task.ld_task_stats(UID) == {"epic": "Alpha", "kind": "problem", "kind_icon": "🐛", "extra": 0}


def test_update_completed_without_session_clears_every_cached_current_work(tmp_path, capsys, ld):
    _d26(ld)
    _seed(tmp_path, {"session_id": SID, "active_work_id": "w1", "active_work_ids": ["w1", "w3"], "current_work": {"id": "w1"}})
    code, _, _ = _task(capsys, "--api", ld.url, "update", "w1", "--state", "completed")
    assert code == 0
    entry = _entry(tmp_path)
    assert (entry["active_work_id"], entry["current_work"], entry["active_work_ids"]) == (None, None, ["w3"])


def test_switch_suspends_the_cached_current_task_and_moves_d26_current_work(tmp_path, capsys, ld):
    _d26(ld)
    _seed(tmp_path, {"session_id": SID, "active_work_id": "w1", "current_work": {"id": "w1"}})
    code, out, _ = _task(capsys, "--api", ld.url, "switch", "--session", UID, "--work", "w2", "--prev-summary", "paused for w2")
    assert code == 0 and json.loads(out)["previous_updated"]
    prev = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w1")
    assert (prev["work_state"], prev["outcome"], prev["outcome_summary"]) == ("suspended", "paused", "paused for w2")
    assert [b["work_id"] for m, p, b in ld.calls if p.endswith("/current-work")] == ["w2"]
    assert _entry(tmp_path)["active_work_id"] == "w2"


def test_handoff_with_session_clears_current_work_and_assigns_the_human(tmp_path, capsys, ld):
    _d26(ld)
    _seed(tmp_path, {"session_id": SID, "active_work_id": "w1", "current_work": {"id": "w1"}})
    code, _, _ = _task(capsys, "--api", ld.url, "handoff", "w1", "--waiting-on", "review", "--summary", "built it", "--session", UID)
    assert code == 0
    body = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w1")
    assert (body["assignee_type"], body["assignee"], body["waiting_on"]) == ("human", "Alex", "review")
    assert next(b for m, p, b in ld.calls if p.endswith("/current-work"))["work_id"] is None
    assert _entry(tmp_path)["current_work"] is None


def test_create_task_requires_kind(capsys, ld):
    code, _, err = _task(capsys, "--api", ld.url, "create", "--title", "New thing")
    assert code == 1 and "--kind is required" in err and not ld.calls


def test_ignore_needs_no_api(tmp_path, capsys):
    code, out, _ = _task(capsys, "ignore", "--session", UID, "--harness", "codex")
    assert code == 0 and json.loads(out)["state"]["ignored"] is True
    entry = _entry(tmp_path)
    assert (entry["harness"], entry["current_work"], entry["ignore_reason"]) == ("cx", None, "quick question")
    assert ld_task.ld_task_stats(UID) == {}


def test_no_api_is_an_error(capsys):
    code, _, err = _task(capsys, "containers")
    assert code == 1 and "no Linked Data API" in err


@pytest.mark.parametrize("who, expected", [("agent/claude", ("agent", "Claude Code", "cc")), ("me", ("human", "Alex", None)),
                                           ("agent/ld-dev", ("agent", "ld-dev", None))])
def test_assignee_from_who(who, expected):
    assert task.assignee_from_who(who) == expected


def test_resolve_session_asks_the_route_the_hook_and_status_line_ask(ld):
    ld.routes[("GET", f"/pm/sessions/{UID}/files")] = {"session": {"id": SID, "uid": UID}, "work_items": []}
    ld.routes[("GET", f"/sessions/{SID}")] = {"session": {"id": SID, "uid": UID, "harness": "cx"}}
    assert task.resolve_session(ld.url, UID) == {"session": {"id": SID, "uid": UID, "harness": "cx"}}
    assert task.resolve_session(ld.url, "unknown-ref") is None  # .. 404 from the files route
    ld.routes[("GET", f"/sessions/{SID}")] = {}
    assert task.resolve_session(ld.url, UID) == {"session": {"id": SID, "uid": UID}}
    ld.routes[("GET", f"/pm/sessions/{UID}/files")] = (500, {"detail": "down"})
    with pytest.raises(task.LdError, match="HTTP 500"):
        task.resolve_session(ld.url, UID)


def test_unknown_session_is_registered_under_its_transcripts_harness_never_a_made_up_one(tmp_path, monkeypatch, ld):
    monkeypatch.setattr(task.Path, "home", lambda: tmp_path)
    ld.routes[("POST", "/sessions/live-ingest")] = {"session_id": SID}
    with pytest.raises(task.LdError, match="harness is unknown"):
        task.ensure_session(ld.url, UID, who="agent/some-agent")
    assert not [c for c in ld.calls if c[0] == "POST"]

    log = tmp_path / ".codex" / "sessions" / "2026" / "01" / "01" / f"rollout-2026-01-01T00-00-00-{UID}.jsonl"
    log.parent.mkdir(parents=True)
    log.touch()
    assert task.ensure_session(ld.url, UID, who="agent/agy") == (SID, UID, "cx")  # .. started from another harness
    assert [b["harness"] for m, _, b in ld.calls if m == "POST"] == ["cx"]


def test_detect_session_only_returns_single_unambiguous_harness_env(monkeypatch):
    assert task.detect_session() is None

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", UID)
    assert task.detect_session() == UID

    # .. nested harness (Claude Code inside Antigravity): never mislink to parent conversation
    monkeypatch.setenv("CLAUDECODE", "1")
    assert task.detect_session() is None

    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    assert task.detect_session() is None  # .. Claude Code without CLAUDE_SESSION_ID never guesses

    monkeypatch.setenv("CLAUDE_SESSION_ID", "cc-exact")
    assert task.detect_session() == "cc-exact"

    monkeypatch.delenv("CLAUDECODE")
    monkeypatch.delenv("CLAUDE_SESSION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", "cx-exact")
    assert task.detect_session() == "cx-exact"


def test_create_auto_links_exact_harness_session_without_hijacking_planned_or_delegated(tmp_path, capsys, monkeypatch, ld):
    _d26(ld)
    ld.routes[("POST", "/pm/work")] = {"work": {**WORK, "id": "w-new", "display_name": "Created task", "path": "Alpha > Created task"}}
    ld.routes[("GET", f"/pm/sessions/{UID}/files")] = {"session": {"id": SID, "uid": UID, "harness": "agy"}}
    ld.routes[("GET", f"/pm/sessions/{SID}/files")] = {"work_items": [
        {"work_id": "w-new", "work_title": "Created task", "work_path": "Alpha > Created task", "work_state": "active",
         "work_kind": "breakfix", "link_status": "active"},
    ]}
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", UID)

    # 1. Active task with no explicit cross-assignee -> auto-links current Antigravity session and updates task_state.json
    code, _, err = _task(capsys, "--api", ld.url, "create", "--title", "Created task", "--kind", "breakfix")
    assert (code, err) == (0, "")
    post_body = next(b for m, p, b in ld.calls if m == "POST" and p == "/pm/work")
    assert post_body["session_id"] == SID
    assert _entry(tmp_path)["active_work_id"] == "w-new"

    # 2. Planned backlog task -> does NOT auto-link or overwrite current_work
    ld.calls.clear()
    code, _, err = _task(capsys, "--api", ld.url, "create", "--title", "Later", "--kind", "feature", "--state", "planned")
    assert (code, err) == (0, "")
    post_body = next(b for m, p, b in ld.calls if m == "POST" and p == "/pm/work")
    assert "session_id" not in post_body

    # 3. Active task explicitly assigned to another named actor -> does NOT hijack current session
    ld.calls.clear()
    code, _, err = _task(capsys, "--api", ld.url, "create", "--title", "For other", "--kind", "chore", "--assignee", "other-agent")
    assert (code, err) == (0, "")
    post_body = next(b for m, p, b in ld.calls if m == "POST" and p == "/pm/work")
    assert "session_id" not in post_body

@pytest.mark.parametrize("existing_assignee, existing_type, existing_harness", [
    ("studio-dispatch", "agent", "agy"),
    ("Codex", "agent", "cx"),
    ("Antigravity", "agent", "agy"),
    ("openclaw", "agent", "openclaw"),
    ("Alex", "human", None),
])
def test_register_preserves_every_existing_assignee_across_states_and_harness(
    tmp_path, capsys, ld, existing_assignee, existing_type, existing_harness,
):
    _d26(ld)
    ld.routes[("GET", "/agents")] = {"items": [
        {"slug": "iot-pm", "harness": "agy", "status": "active", "enabled": True, "active_session_uid": UID, "active_session_id": SID},
    ]}
    ld.routes[("GET", "/pm/work/w1")] = {"work": {
        **WORK, "assignee": existing_assignee, "assignee_type": existing_type, "assignee_harness": existing_harness,
    }}

    for extra in ([], ["--state", "in_progress", "--harness", "cc"]):
        ld.calls.clear()
        code, _, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--work", "w1", "--who", "agent/claude", *extra)
        assert (code, err) == (0, "")
        patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w1")
        assert "assignee" not in patch
        assert "assignee_type" not in patch
        assert "assignee_harness" not in patch


def test_register_fills_unassigned_task_and_respects_explicit_assignee(tmp_path, capsys, ld):
    _d26(ld)
    # 1. Truly unassigned task gets default harness assignee for non-persistent session.
    ld.routes[("GET", "/pm/work/w1")] = {"work": {**WORK, "assignee": None, "assignee_type": "unassigned", "assignee_harness": None}}
    code, _, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--work", "w1", "--who", "agent/claude")
    assert (code, err) == (0, "")
    patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w1")
    assert (patch["assignee"], patch["assignee_type"], patch["assignee_harness"]) == ("Claude Code", "agent", "cc")

    # 2. Persistent agent without --who fills its own slug and harness on an unassigned task.
    ld.calls.clear()
    (tmp_path / "state" / "agents_cache.json").unlink(missing_ok=True)
    ld.routes[("GET", "/agents")] = {"items": [
        {"slug": "iot-pm", "harness": "agy", "status": "active", "enabled": True, "active_session_uid": UID, "active_session_id": SID},
    ]}
    ld.routes[("GET", "/pm/work/w1")] = {"work": {**WORK, "assignee": "unassigned", "assignee_type": "unassigned", "assignee_harness": None}}
    code, _, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--work", "w1")
    assert (code, err) == (0, "")
    patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w1")
    assert (patch["assignee"], patch["assignee_type"], patch["assignee_harness"]) == ("iot-pm", "agent", "agy")

    # 3. Explicit --assignee reassigns an existing task, while explicit generic --assignee still protects a named persistent agent.
    ld.calls.clear()
    ld.routes[("GET", "/pm/work/w1")] = {"work": {**WORK, "assignee": "Antigravity", "assignee_type": "agent", "assignee_harness": "agy"}}
    code, _, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--work", "w1", "--assignee", "iot-pm", "--who", "agent/claude")
    assert (code, err) == (0, "")
    patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w1")
    assert (patch["assignee"], patch["assignee_type"]) == ("iot-pm", "agent") and "assignee_harness" not in patch

    ld.calls.clear()
    ld.routes[("GET", "/pm/work/w1")] = {"work": {**WORK, "assignee": "studio-dispatch", "assignee_type": "agent", "assignee_harness": "agy"}}
    code, _, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--work", "w1", "--assignee", "Claude Code", "--who", "agent/claude")
    assert (code, err) == (0, "")
    patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w1")
    assert "assignee" not in patch and "assignee_type" not in patch and "assignee_harness" not in patch


def test_register_fails_loudly_without_patching_when_work_fetch_fails(tmp_path, capsys, ld):
    _d26(ld)
    ld.routes[("GET", "/pm/work/w1")] = (500, {"detail": "db error"})
    code, _, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--work", "w1", "--who", "agent/claude")
    assert code == 1 and "HTTP 500" in err
    assert not [c for c in ld.calls if c[0] == "PATCH" and c[1] == "/pm/work/w1"]


def test_switch_and_update_preserve_existing_assignees_and_harness(tmp_path, capsys, ld):
    _d26(ld)
    ld.routes[("GET", "/pm/work/w2")] = {"work": {**WORK, "id": "w2", "assignee": "Codex", "assignee_type": "agent", "assignee_harness": "cx"}}
    _seed(tmp_path, {"session_id": SID, "active_work_id": "w1", "current_work": {"id": "w1"}})

    code, _, err = _task(capsys, "--api", ld.url, "switch", "--session", UID, "--work", "w2", "--state", "in_progress", "--who", "agent/claude")
    assert (code, err) == (0, "")
    for wid in ("w1", "w2"):
        patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == f"/pm/work/{wid}")
        assert "assignee" not in patch and "assignee_type" not in patch and "assignee_harness" not in patch

    # update --assignee-type agent preserves even a generic harness assignee (Codex) so server cannot wipe it to default.
    ld.calls.clear()
    code, _, err = _task(capsys, "--api", ld.url, "update", "w2", "--assignee-type", "agent", "--who", "agent/claude")
    assert (code, err) == (0, "")
    patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w2")
    assert patch["assignee_type"] == "agent" and patch["assignee"] == "Codex"

    # update with --session + --harness (no --assignee) does not overwrite existing assignee_harness on the work item.
    ld.calls.clear()
    code, _, err = _task(capsys, "--api", ld.url, "update", "w2", "--state", "active", "--session", UID, "--harness", "cc", "--who", "agent/claude")
    assert (code, err) == (0, "")
    patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w2")
    assert "assignee" not in patch and "assignee_harness" not in patch

    # Explicit update --harness (without --session) DOES set assignee_harness.
    ld.calls.clear()
    code, _, err = _task(capsys, "--api", ld.url, "update", "w2", "--harness", "agy", "--who", "agent/claude")
    assert (code, err) == (0, "")
    patch = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/w2")
    assert patch["assignee_harness"] == "agy"


def test_link_never_patches_work_item(tmp_path, capsys, ld):
    _d26(ld)
    code, _, err = _task(capsys, "--api", ld.url, "link", "--session", UID, "--work", "w1", "--who", "agent/claude")
    assert (code, err) == (0, "")
    assert not [c for c in ld.calls if c[0] == "PATCH" and c[1].startswith("/pm/work/")]


def test_create_and_register_surface_hidden_proposal_visibility_and_stderr_warning(tmp_path, capsys, ld):
    _d26(ld)
    proposal_resp = {
        "id": "w_prop",
        "status": "new",
        "proposal": True,
        "proposed": True,
        "visible": False,
        "waits_because": "it is not under an active Project or Epic",
        "warning": "PROPOSAL, NOT VISIBLE in any task list or agent queue until Alex approves it: it is not under an active Project or Epic.",
    }
    ld.routes[("POST", "/pm/work")] = proposal_resp
    ld.routes[("GET", "/pm/work/w_prop")] = {"work": {
        "id": "w_prop", "display_name": "Standalone idea", "path": "Standalone idea", "status": "new",
        "work_state": None, "kind": "feature", "meta": {"waits_because": "it is not under an active Project or Epic"},
    }}

    # 1. register --title preserves proposal/visible/waits_because/warning, warns on stderr, and does not call /current-work.
    code, out, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--title", "Standalone idea", "--kind", "feature", "--who", "agent/claude")
    assert code == 0
    res = json.loads(out)
    assert res["proposal"] is True
    assert res["visible"] is False
    assert res["waits_because"] == "it is not under an active Project or Epic"
    assert "PROPOSAL, NOT VISIBLE" in res["warning"]
    assert res["current_work_id"] is None
    assert "WARNING: task created as hidden proposal" in err
    assert "not under an active Project or Epic" in err
    assert not [c for c in ld.calls if c[0] == "PATCH" and c[1].endswith("/current-work")]

    # 2. create --title preserves fields and prints warning on stderr (even when only visible=False + waits_because are returned).
    ld.calls.clear()
    ld.routes[("POST", "/pm/work")] = {"id": "w_prop", "visible": False, "waits_because": "confidence is below 0.8"}
    code, out, err = _task(capsys, "--api", ld.url, "create", "--session", UID, "--title", "Low conf", "--kind", "problem", "--who", "agent/claude")
    assert code == 0
    res2 = json.loads(out)
    assert res2["proposal"] is True
    assert res2["visible"] is False
    assert res2["waits_because"] == "confidence is below 0.8"
    assert "WARNING: task created as hidden proposal" in err
    assert "confidence is below 0.8" in err

    # 3. Normal visible created task emits NO warning on stderr.
    ld.calls.clear()
    ld.routes[("POST", "/pm/work")] = {"id": "w1", "status": "active", "proposal": False, "visible": True, "warning": None}
    code, out, err = _task(capsys, "--api", ld.url, "register", "--session", UID, "--title", "Visible task", "--kind", "feature", "--who", "agent/claude")
    assert (code, err) == (0, "")
    res3 = json.loads(out)
    assert res3["proposal"] is False and res3["visible"] is True and res3["current_work_id"] == "w1"


def test_harness_prefixed_session_uid_is_normalized_everywhere(tmp_path, capsys, monkeypatch, ld):
    _d26(ld)
    monkeypatch.setattr(ld_task, "_fetch_work_detail", lambda _wid, timeout=0.6: {})
    prefixed = f"agy:{UID}"

    code, out, err = _task(capsys, "--api", ld.url, "register", "--session", prefixed, "--work", "w1", "--who", "agent/agy")
    assert (code, err) == (0, "")
    res = json.loads(out)
    assert res["session_id"] == SID
    assert res["session_uid"] == UID
    assert not [c for c in ld.calls if c[1] == "/sessions/live-ingest"]
    sessions = json.loads((tmp_path / "state" / "task_state.json").read_text(encoding="utf-8"))["sessions"]
    assert UID in sessions and prefixed not in sessions
    assert ld_task.ld_task_stats(prefixed) == {"epic": "Alpha", "kind": "problem", "kind_icon": "🐛", "extra": 0}

    # Unknown prefixed session infers harness from prefix and strips prefix before ingest_stub.
    new_uid = "99999999-2222-4333-8444-555555555555"
    ld.routes[("POST", "/sessions/live-ingest")] = {"session_id": "20010101-0000-8000-8000-000000000099"}
    sid_new, suid_new, sharn_new = task.ensure_session(ld.url, f"agy:{new_uid}")
    assert (sid_new, suid_new, sharn_new) == ("20010101-0000-8000-8000-000000000099", new_uid, "agy")
    posted = [b for m, p, b in ld.calls if p == "/sessions/live-ingest"]
    assert posted[-1]["session_uid"] == new_uid and posted[-1]["harness"] == "agy"


def test_projects_subcommand_and_containers_alias(capsys, ld):
    ld.routes[("GET", "/pm/work")] = {
        "items": [
            {"id": "e1", "type": "epic", "path": "Infrastructure"},
            {"id": "p1", "type": "project", "path": "Infrastructure > Hosts"},
            {"id": "t1", "type": "task", "path": "Infrastructure > Hosts > Fix thing"},
        ]
    }
    code1, out1, err1 = _task(capsys, "--api", ld.url, "projects")
    code2, out2, err2 = _task(capsys, "--api", ld.url, "containers")
    assert (code1, err1) == (0, "")
    assert (code2, err2) == (0, "")
    assert out1 == out2
    assert "e1\tepic\tInfrastructure" in out1
    assert "p1\tproject\tInfrastructure > Hosts" in out1
    assert "t1" not in out1
    called_paths = [p for m, p, _ in ld.calls if m == "GET"]
    assert any("type=epic" in p for p in called_paths)
    assert any("type=project" in p for p in called_paths)


def test_sequential_work_codes_accepted_and_displayed_prominently(tmp_path, capsys, monkeypatch, ld):
    _d26(ld)
    monkeypatch.setattr(ld_task, "_fetch_work_detail", lambda _wid, timeout=0.6: {})
    coded_work = {
        **WORK,
        "id": "00030101-a2b1-8188-9627-eb8ab7c36896",
        "code": "AGENT-101",
        "display_name": "Sequential IDs",
        "path": "Agentic Platform > Project Manager > Sequential IDs",
    }
    ld.routes[("GET", "/pm/work/AGENT-101")] = {"work": coded_work}
    ld.routes[("PATCH", "/pm/work/AGENT-101")] = {"id": coded_work["id"], "code": "AGENT-101", "work_state": "active"}
    ld.routes[("POST", "/pm/work/LD-17/merge")] = {"ok": True, "source_id": "s1", "target_id": coded_work["id"]}
    ld.routes[("GET", "/pm/work")] = {
        "items": [
            {"id": "e1", "code": "AGENT-1", "type": "epic", "status": "active", "path": "Agentic Platform"},
            {"id": coded_work["id"], "code": "AGENT-101", "type": "task", "kind": "feature", "status": "active",
             "work_state": "active", "assignee": "ld-dev", "path": coded_work["path"]},
        ]
    }
    ld.routes[("GET", f"/pm/sessions/{SID}/files")] = {"work_items": [
        {"work_id": coded_work["id"], "work_code": "AGENT-101", "work_title": "Sequential IDs",
         "work_path": coded_work["path"], "work_state": "active", "work_kind": "feature", "link_status": "active"},
    ]}

    # 1. Overview, projects, search, and session display sequential codes prominently (2-5 letter prefixes)
    assert task.normalize_work_ref("cv-12") == "CV-12"
    assert task.normalize_work_ref("ld-17") == "LD-17"
    assert task.normalize_work_ref("iot-5") == "IOT-5"
    assert task.normalize_work_ref("agent-101") == "AGENT-101"
    assert task.normalize_work_ref("infra-42") == "INFRA-42"

    c_ov, out_ov, err_ov = _task(capsys, "--api", ld.url)
    assert (c_ov, err_ov) == (0, "")
    assert "[epic] AGENT-1  Agentic Platform" in out_ov
    assert "AGENT-101  [active | ld-dev]  Agentic Platform > Project Manager > Sequential IDs" in out_ov

    c_pr, out_pr, err_pr = _task(capsys, "--api", ld.url, "projects")
    assert (c_pr, err_pr) == (0, "")
    assert "AGENT-1\tepic\tAgentic Platform" in out_pr

    c_sr, out_sr, err_sr = _task(capsys, "--api", ld.url, "search", "agent-101")
    assert (c_sr, err_sr) == (0, "")
    assert "AGENT-101\ttask/feature\tactive/active\tld-dev" in out_sr

    c_ss, out_ss, err_ss = _task(capsys, "--api", ld.url, "session", UID)
    assert (c_ss, err_ss) == (0, "")
    assert "AGENT-101  [active | active |" in out_ss

    # 2. Lowercase sequential codes accepted and normalized on register, update, merge (2-5 letter prefixes)
    c_reg, out_reg, err_reg = _task(
        capsys, "--api", ld.url, "register", "--session", UID, "--work", "agent-101", "--who", "agent/agy",
    )
    assert (c_reg, err_reg) == (0, "")
    reg_res = json.loads(out_reg)
    assert reg_res["work_id"] == coded_work["id"]
    assert reg_res["code"] == "AGENT-101"
    assert _entry(tmp_path)["current_work"]["code"] == "AGENT-101"

    c_upd, out_upd, err_upd = _task(
        capsys, "--api", ld.url, "update", "agent-101", "--parent", "agent-1", "--who", "agent/agy",
    )
    assert (c_upd, err_upd) == (0, "")
    patch_body = next(b for m, p, b in ld.calls if m == "PATCH" and p == "/pm/work/AGENT-101" and "parent_id" in b)
    assert patch_body["parent_id"] == "AGENT-1"

    c_mrg, out_mrg, err_mrg = _task(
        capsys, "--api", ld.url, "merge", "ld-17", "--into", "agent-101", "--who", "agent/agy",
    )
    assert (c_mrg, err_mrg) == (0, "")
    merge_body = next(b for m, p, b in ld.calls if m == "POST" and p == "/pm/work/LD-17/merge")
    assert merge_body["target_work_id"] == "AGENT-101"
