"""`statusline hook`: export, task context and task_state.json sync, SessionEnd cleanup, against a local stand-in for d26."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from statusline import clean, hook, ld_task, quota_push

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
UID = "11111111-2222-4333-8444-555555555555"
SID = "20010101-0000-8000-8000-000000000001"


@pytest.fixture
def ld():
    """A d26 stand-in: `routes[(method, path prefix)]` answers an object, `(status, object)`, or a callable of the body."""
    calls: list[tuple[str, str, object]] = []
    routes: dict[tuple[str, str], object] = {}

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            size = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(size) if size else b""
            body = json.loads(raw) if raw.strip() else None
            path = self.path.removeprefix("/ld/v1")
            calls.append((self.command, path, body))
            match = max((k for k in routes if k[0] == self.command and path.startswith(k[1])), key=lambda k: len(k[1]), default=None)
            answer = routes[match] if match else (404, {"detail": "not found"})
            answer = answer(body) if callable(answer) else answer
            status, obj = answer if isinstance(answer, tuple) else (200, answer)
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_PUT = _serve

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/ld/v1", calls=calls, routes=routes)
    server.shutdown()


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    for key in ("LD_API", "LD_AGENT_WHO", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_SESSION_ID",
                "CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_HOME", "OPENCLAW_SESSION_ID", "OPENCLAW_AGENT",
                "HERMES_SESSION_ID", "HERMES_AGENT"):
        monkeypatch.delenv(key, raising=False)
    for key in [k for k in os.environ if k.startswith(("ANTIGRAVITY_", "AGY_"))]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(ld_task, "glob", lambda _key: None)
    monkeypatch.setattr(quota_push, "AGY_DAEMON", tmp_path / "agy-daemon")  # .. never this host's Antigravity hub


def _d26(ld, *, files=None, ingest_status=200):
    ld.routes[("GET", "/agents")] = {"items": []}
    ld.routes[("POST", "/sessions/live-ingest")] = lambda body: (ingest_status, {"detail": "down"}) if body["messages"] else {"session_id": SID}
    ld.routes[("GET", f"/pm/sessions/{SID}/files")] = files or {"work_items": [], "current_work_id": None}
    ld.routes[("GET", "/pm/work")] = {"items": [
        {"id": "e1", "type": "epic", "path": "Platform", "status": "active"},
        {"id": "t9", "type": "task", "path": "Platform > Open thing", "status": "active", "work_state": "planned"},
    ]}


def _cc_transcript(home: Path, lines: list[dict]) -> Path:
    path = home / ".claude" / "projects" / "-work" / f"{UID}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
    return path


def _prompt(text: str, n: int = 1) -> dict:
    return {"type": "user", "uuid": f"u{n}", "timestamp": "2026-12-22T10:00:00Z", "cwd": "/work",
            "message": {"role": "user", "content": text}}


def _answer(text: str, n: int = 2) -> dict:
    return {"type": "assistant", "uuid": f"a{n}", "timestamp": "2026-12-22T10:00:05Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def _run(monkeypatch, capsys, payload: dict, *argv: str) -> tuple[int, dict, str]:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    code = 0
    try:
        hook.main(list(argv))
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, json.loads(out) if out.strip() else {}, err


def _state(tmp_path: Path, name: str = "task_state.json") -> dict:
    return json.loads((tmp_path / "state" / name).read_text(encoding="utf-8"))


def test_prompt_exports_new_turns_injects_unbound_context_and_syncs_state(tmp_path, monkeypatch, capsys, ld):
    _d26(ld)
    transcript = _cc_transcript(tmp_path, [_prompt("Fix the flaky export of sessions"), _answer("On it.")])
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": UID, "transcript_path": str(transcript), "cwd": "/work"}

    code, out, err = _run(monkeypatch, capsys, payload, "--api", ld.url)

    assert (code, err) == (0, "")
    text = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert f'session_uid="{UID}"' in text and 'state="unbound"' in text and "[epic] e1  Platform" in text
    assert "statusline task register --session" in text
    sent = [b for m, p, b in ld.calls if p == "/sessions/live-ingest" and b["messages"]]
    assert len(sent) == 1
    assert [(t["role"], t.get("turn")) for t in sent[0]["messages"]] == [("user", "prompt"), ("assistant", None)]
    assert sent[0]["harness"] == "cc" and sent[0]["status"] == "active" and sent[0]["cwd"] == "/work"
    assert _state(tmp_path, "state.json")[os.path.normcase(str(transcript))]["bytes"] == transcript.stat().st_size
    entry = _state(tmp_path)["sessions"][UID]
    assert entry["session_id"] == SID and entry["harness"] == "cc" and entry["current_work"] is None

    ld.calls.clear()
    code, _, _ = _run(monkeypatch, capsys, payload, "--api", ld.url)
    assert code == 0
    assert not [c for c in ld.calls if c[1] == "/sessions/live-ingest"]  # .. nothing new: no export, no second stub


def test_session_start_binds_current_work_the_status_line_renders(tmp_path, monkeypatch, capsys, ld):
    work = {"work_id": "w1", "work_title": "Fix UI", "work_path": "Project Alpha > Tracker > Fix UI",
            "work_state": "active", "work_kind": "problem", "link_status": "active", "assignee": "dev"}
    _d26(ld, files={"work_items": [work], "current_work_id": "w1", "current_work_updated_at": "2026-12-22T10:00:00Z"})
    monkeypatch.setattr(ld_task, "_fetch_work_detail", lambda _wid, timeout=0.6: {})
    payload = {"hook_event_name": "SessionStart", "session_id": UID, "source": "startup",
               "transcript_path": str(tmp_path / ".claude" / "projects" / "-w" / f"{UID}.jsonl")}

    code, out, _ = _run(monkeypatch, capsys, payload, "--api", ld.url)

    assert code == 0
    text = out["hookSpecificOutput"]["additionalContext"]
    assert 'state="bound"' in text and "Project Alpha > Tracker > Fix UI (id=w1, work_state=active)" in text
    entry = _state(tmp_path)["sessions"][UID]
    assert entry["active_work_id"] == "w1" and entry["current_work"]["kind"] == "problem"
    assert ld_task.ld_task_stats(UID) == {"epic": "Project Alpha", "kind": "problem", "kind_icon": "🐛", "extra": 0}


def test_agy_first_invocation_injects_steps_and_later_invocations_do_not(tmp_path, monkeypatch, capsys, ld):
    _d26(ld)
    first = {"hookEventName": "PreInvocation", "conversationId": UID, "invocationNum": 0, "transcriptPath": ""}
    code, out, _ = _run(monkeypatch, capsys, first, "--api", ld.url)
    assert code == 0 and "<ld-task-context" in out["injectSteps"][0]["systemMessage"]["systemMessage"]
    code, out, _ = _run(monkeypatch, capsys, {**first, "invocationNum": 3}, "--api", ld.url)
    assert (code, out) == (0, {})


def test_export_failure_is_reported_after_context_runs(tmp_path, monkeypatch, capsys, ld):
    _d26(ld, ingest_status=500)
    transcript = _cc_transcript(tmp_path, [_prompt("Something to export"), _answer("ok")])
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": UID, "transcript_path": str(transcript)}
    code, out, err = _run(monkeypatch, capsys, payload, "--api", ld.url)
    assert code == 1 and "export: HTTP 500 POST" in err and "context" not in err
    assert "<ld-task-context" in out["hookSpecificOutput"]["additionalContext"]
    assert not (tmp_path / "state" / "state.json").exists()  # .. the mark stays, so the next event sends these lines


def test_session_end_completes_and_archives_a_transcript_nobody_typed_in(tmp_path, monkeypatch, capsys, ld):
    _d26(ld)
    archive = tmp_path / "archive"
    monkeypatch.setattr(clean, "config", lambda: {"home": tmp_path, "roots": {"cc": [".claude/projects"], "cx": [], "agy": []},
                                                  "archive": archive, "keep_hours": 24.0})
    empty = _cc_transcript(tmp_path, [
        {"type": "user", "uuid": "u1", "timestamp": "2026-12-22T10:00:00Z", "isMeta": True,
         "message": {"role": "user", "content": "<local-command-caveat>Caveat</local-command-caveat>"}},
        {"type": "user", "uuid": "u2", "timestamp": "2026-12-22T10:00:01Z",
         "message": {"role": "user", "content": "<command-name>/login</command-name>"}},
    ])
    (empty.with_suffix("") / "tool-results").mkdir(parents=True)
    (empty.with_suffix("") / "tool-results" / "r.txt").write_text("x")
    payload = {"hook_event_name": "SessionEnd", "session_id": UID, "transcript_path": str(empty)}

    code, _, err = _run(monkeypatch, capsys, payload, "--api", ld.url, "--clean-empty")

    assert (code, err) == (0, "")
    assert [b["status"] for m, p, b in ld.calls if p == "/sessions/live-ingest"][-1] == "completed"
    assert not empty.exists() and not empty.with_suffix("").exists()
    moved = archive / ".claude" / "projects" / "-work"
    assert (moved / empty.name).is_file() and (moved / UID / "tool-results" / "r.txt").read_text() == "x"


def test_session_end_keeps_a_transcript_a_person_typed_in(tmp_path, monkeypatch, capsys, ld):
    _d26(ld)
    monkeypatch.setattr(clean, "config", lambda: pytest.fail("a human transcript needs no archive configuration"))
    transcript = _cc_transcript(tmp_path, [_prompt("Please refactor the exporter"), _answer("Done")])
    payload = {"hook_event_name": "SessionEnd", "session_id": UID, "transcript_path": str(transcript)}
    code, _, _ = _run(monkeypatch, capsys, payload, "--api", ld.url, "--clean-empty")
    assert code == 0 and transcript.is_file()


def test_hook_dispatch_imports_no_heavy_modules(tmp_path):
    script = (
        "import io, json, sys\n"
        "sys.argv = ['statusline', 'hook', '--api', 'http://127.0.0.1:1']\n"
        "sys.stdin = io.StringIO(json.dumps({'hook_event_name': 'Stop', 'session_id': 'sess-1', 'transcript_path': ''}))\n"
        "from statusline.__main__ import _dispatch\n"
        "try:\n    _dispatch()\nexcept SystemExit:\n    pass\n"
        "print(json.dumps(sorted(m for m in ('gppu', 'jinja2', 'yaml', 'httpx') if m in sys.modules)), file=sys.stderr)\n"
    )
    env = {**os.environ, "PYTHONPATH": REPO_ROOT, "LD_TASK_STATE_DIR": str(tmp_path), "STATUSLINE_CACHE_DIR": str(tmp_path)}
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=30)
    assert json.loads(r.stderr.strip().splitlines()[-1]) == []


def _linked(wid: str, assignee: str, link_ts: str, *, state: str = "active", link_status: str = "active") -> dict:
    return {"id": wid, "title": wid, "path": f"Platform > {wid}", "work_state": state, "link_status": link_status,
            "link_created": link_ts, "assignee": assignee}


def test_sync_current_work_is_none_when_d26_has_none():
    tasks = [_linked("w-new", "dev-agent", "2026-12-22T10:00:00Z")]
    for updated in (None, "2026-12-20T10:30:00Z"):  # .. never set, or cleared before the task was linked
        remote = {"has_current_work": True, "current_work_id": None, "current_work": None, "current_work_updated_at": updated}
        assert hook.sync_current_work({}, tasks, [], remote) == (None, [], None)


def test_session_start_uses_the_session_d26_has_and_lists_its_task_without_making_it_current(tmp_path, monkeypatch, capsys, ld):
    work = {"work_id": "w1", "work_title": "Fix UI", "work_path": "Project Alpha > Tracker > Fix UI", "work_state": "active",
            "work_kind": "problem", "link_status": "active", "link_created": "2026-12-22T10:00:00Z"}
    _d26(ld, files={"session": {"id": SID, "uid": UID}, "work_items": [work], "current_work_id": None})
    ld.routes[("GET", f"/pm/sessions/{UID}/files")] = {"session": {"id": SID, "uid": UID}}
    payload = {"hook_event_name": "SessionStart", "session_id": UID, "source": "startup", "transcript_path": ""}

    code, out, _ = _run(monkeypatch, capsys, payload, "--api", ld.url)

    assert code == 0 and "Project Alpha > Tracker > Fix UI (id=w1" in out["hookSpecificOutput"]["additionalContext"]
    entry = _state(tmp_path)["sessions"][UID]
    assert (entry["session_id"], entry["active_work_id"], entry["current_work"]) == (SID, None, None)
    assert not [c for c in ld.calls if c[1] == "/sessions/live-ingest"]  # .. no second registration


def test_cached_session_id_merged_into_another_row_is_replaced(tmp_path, monkeypatch, capsys, ld):
    _d26(ld)
    merged = "20010101-0000-8000-8000-000000000002"
    ld.routes[("GET", f"/pm/sessions/{merged}/files")] = {"session": {"id": SID, "uid": UID}, "work_items": [], "current_work_id": None}
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "task_state.json").write_text(json.dumps({"sessions": {UID: {"session_id": merged}}}), encoding="utf-8")
    payload = {"hook_event_name": "SessionStart", "session_id": UID, "source": "startup", "transcript_path": ""}
    assert _run(monkeypatch, capsys, payload, "--api", ld.url)[0] == 0
    assert _state(tmp_path)["sessions"][UID]["session_id"] == SID


def test_transcript_names_the_harness_before_the_environment(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    assert hook.infer_cc_or_cx("/home/user/.codex/sessions/2026/01/01/rollout-x.jsonl") == "cx"
    monkeypatch.setenv("CODEX_THREAD_ID", "t")
    assert hook.infer_cc_or_cx("/home/user/.claude/projects/-work/x.jsonl") == "cc"
    assert hook.infer_cc_or_cx("") == "cx"


def test_persistent_agent_context_names_the_current_session_task():
    agent = {"slug": "dev-agent", "role": "developer", "domain": "Platform", "kind": "dev"}
    common = dict(session_uid=UID, session_id=SID, harness="cc", tasks=[], cat={}, topic_switch=False, agent=agent, items=[],
                  assigned=[])
    text = hook.context_text(**common, current={"id": "w1", "title": "Fix UI", "path": "Alpha > Fix UI"})
    assert "Current session task: Alpha > Fix UI (id=w1)" in text
    assert f"Current session task: none — run `{hook.task_cli()} register|switch --session {UID} --work <task-id>`" in \
        hook.context_text(**common)


def test_compact_orchestrator_context_stays_under_1kb_even_with_many_assigned_tasks():
    items = [
        {"slug": "ld-pm", "role": "Linked Data Project Manager", "domain": "Linked Data", "kind": "pm", "harness": "agy",
         "description": "Very long description " * 20},
        {"slug": "ld-dev", "role": "Linked Data Developer", "domain": "Linked Data", "kind": "dev", "harness": "agy"},
        {"slug": "infra-pm", "role": "Infrastructure Manager", "domain": "Infrastructure", "kind": "pm", "harness": "agy"},
        {"slug": "infra-ops", "role": "Infra Ops", "domain": "Infrastructure", "kind": "ops", "harness": "agy"},
        {"slug": "iot-pm", "role": "IoT PM", "domain": "IoT", "kind": "pm", "harness": "agy"},
        {"slug": "iot-dev", "role": "IoT Dev", "domain": "IoT", "kind": "dev", "harness": "agy"},
        {"slug": "architect", "role": "System Architect", "domain": "Platform", "kind": "architect", "harness": "agy"},
    ]
    many_tasks = [
        {"id": f"00030101-a2a9-8000-0000-{i:012d}", "title": f"Task {i}",
         "path": f"Infrastructure > Hosts > Harness > Long task description number {i}", "work_state": "active"}
        for i in range(25)
    ]
    for slug in ("ld-pm", "architect", "iot-pm", "infra-pm"):
        agent = next(a for a in items if a["slug"] == slug)
        text = hook.context_text(
            session_uid=UID, session_id=SID, harness="agy", tasks=[], cat={}, topic_switch=False,
            agent=agent, items=items, assigned=many_tasks, current=None,
        )
        assert len(text.encode("utf-8")) < 1024, f"{slug} context too large: {len(text.encode('utf-8'))} bytes"
        assert f'slug="{slug}"' in text
        assert f'prompt_path="~/.gemini/config/agents/{slug}.md"' in text
        assert "HARD BOUNDARY:" in text
        assert "Long task description number 0" not in text

        bound_text = hook.context_text(
            session_uid=UID, session_id=SID, harness="agy", tasks=[], cat={}, topic_switch=False,
            agent=agent, items=items, assigned=many_tasks,
            current={"id": "00030101-a2a9-8a83-9adf-42a92602bfd1", "title": "Rollover fix",
                     "path": "Infrastructure > Hosts > Harness > Rollover fix"},
        )
        assert len(bound_text.encode("utf-8")) < 1024
        assert "Current task: Infrastructure > Hosts > Harness > Rollover fix" in bound_text


def test_session_start_exports_claude_session_id_and_sorts_open_tasks_by_recency(tmp_path, monkeypatch, capsys, ld):
    env_file = tmp_path / "claude.env"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env_file))
    _d26(ld, files={"session": {"id": SID, "uid": UID}, "work_items": [], "current_work_id": None})
    ld.routes[("GET", f"/pm/sessions/{UID}/files")] = {"session": {"id": SID, "uid": UID}}
    ld.routes[("GET", "/pm/work?status=active&type=epic,project&limit=500")] = {"items": []}
    ld.routes[("GET", "/pm/work?status=active&limit=200")] = {
        "items": [
            {"id": "w-old", "type": "task", "status": "active", "flags": 0, "work_state": "active",
             "path": "Linked Data > Old task", "updated": "2026-10-01T10:00:00Z"},
            {"id": "w-newest", "type": "task", "status": "active", "flags": 0, "work_state": "active",
             "path": "Linked Data > Newest task", "updated": "2026-12-24T20:00:00Z"},
            {"id": "w-mid", "type": "task", "status": "active", "flags": 0, "work_state": "active",
             "path": "Linked Data > Mid task", "updated": "2026-12-10T10:00:00Z"},
        ]
    }
    payload = {"hook_event_name": "SessionStart", "session_id": UID, "source": "startup", "transcript_path": ""}

    code, out, _ = _run(monkeypatch, capsys, payload, "--api", ld.url)
    assert code == 0
    assert env_file.is_file()
    assert f"export CLAUDE_SESSION_ID={UID}" in env_file.read_text(encoding="utf-8")

    # Running SessionStart again does not duplicate the export line.
    assert hook.export_claude_session_id("cc", "SessionStart", UID) is True
    assert env_file.read_text(encoding="utf-8").count("export CLAUDE_SESSION_ID=") == 1
    assert hook.export_claude_session_id("cx", "SessionStart", "cx-uid") is False

    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert ctx.index("w-newest") < ctx.index("w-mid") < ctx.index("w-old")


def test_agy_subagent_sender_detects_parent_and_streams_usage_on_tool_only_turns(tmp_path, monkeypatch, capsys, ld):
    _d26(ld)
    caller_uid = "610ee30b-b300-4d4b-8677-fb5e8f27eae3"
    transcript = tmp_path / ".gemini" / "antigravity-cli" / "brain" / UID / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    lines = [
        {"step_index": 0, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-25T01:35:42Z",
         "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-25T01:35:41Z sender={caller_uid} content=Audit sessions\n</SYSTEM_MESSAGE>"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-25T01:35:44Z",
         "model": "gemini-pro-orchestrator-neon", "input_tokens": 12000, "cache_read_tokens": 4000, "output_tokens": 500,
         "tool_calls": [{"name": "run_command"}]},
    ]
    transcript.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
    payload = {"hookEventName": "Stop", "conversationId": f"agy:{UID}", "transcriptPath": str(transcript), "cwd": "/home/alex/CRAP"}

    code, out, err = _run(monkeypatch, capsys, payload, "--api", ld.url)
    assert (code, out, err) == (0, {}, "")
    ingests = [b for m, p, b in ld.calls if p == "/sessions/live-ingest"]
    assert len(ingests) == 1
    body = ingests[0]
    assert body["session_uid"] == UID
    assert body["subagent"] is True
    assert body["parent_uid"] == caller_uid
    assert body["messages"] == []
    assert body["ended_at"] == "2026-12-25T01:35:44Z"
    assert body["usage"]["input_tokens"] == 12000
    assert body["usage"]["cache_read_tokens"] == 4000
    assert body["usage"]["output_tokens"] == 500

    # A repeat Stop with no new transcript lines does not emit a redundant live-ingest POST.
    ld.calls.clear()
    code2, out2, err2 = _run(monkeypatch, capsys, payload, "--api", ld.url)
    assert (code2, out2, err2) == (0, {}, "")
    assert [b for m, p, b in ld.calls if p == "/sessions/live-ingest"] == []


def test_agy_preinvocation_retries_context_after_transient_turn0_failure(tmp_path, monkeypatch, capsys, ld):
    _d26(ld)
    ld.routes[("GET", "/agents")] = (502, {"detail": "restarting"})
    first = {"hookEventName": "PreInvocation", "conversationId": UID, "invocationNum": 0, "transcriptPath": ""}
    code, out, err = _run(monkeypatch, capsys, first, "--api", ld.url)
    assert code == 1 and "context: HTTP 502" in err and out == {}

    # API recovers before invocationNum=1: hook retries context injection once, then skips invocationNum=2.
    ld.routes[("GET", "/agents")] = {"items": []}
    code1, out1, err1 = _run(monkeypatch, capsys, {**first, "invocationNum": 1}, "--api", ld.url)
    assert (code1, err1) == (0, "")
    assert "<ld-task-context" in out1["injectSteps"][0]["systemMessage"]["systemMessage"]

    code2, out2, err2 = _run(monkeypatch, capsys, {**first, "invocationNum": 2}, "--api", ld.url)
    assert (code2, out2, err2) == (0, {}, "")
