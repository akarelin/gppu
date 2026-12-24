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
