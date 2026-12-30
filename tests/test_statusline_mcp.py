"""Tests for `statusline mcp` (stdio Linked Data MCP server) and updated `<ld-task-context>`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from statusline import hook, ld_task, mcp_server

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
UID = "11111111-2222-4333-8444-555555555555"
SID = "20010101-0000-8000-8000-000000000001"


@pytest.fixture
def ld():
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
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(ld_task, "glob", lambda _key: None)


def test_mcp_initialize_list_and_read_tools(ld):
    ld.routes[("GET", "/openapi/catalog")] = {
        "ok": True,
        "services": {"ld-api": {"status": "ok", "endpoint_count": 2}},
        "total": 2,
        "endpoints": [
            {"method": "GET", "path": "/ld/v1/fs/search", "service": "ld-fs", "summary": "FS Search"},
            {"method": "GET", "path": "/ld/v1/pm/work", "service": "ld-pm", "summary": "PM Work"},
        ],
    }
    ld.routes[("GET", "/fs/search")] = {"total": 1, "items": [{"uri": "file://alex-pc/D:/Dev/CRAP/README.md"}]}
    ld.routes[("GET", "/timeline/all-my-text/search")] = {"total": 1, "items": [{"id": "n1", "text": "photo indexer"}]}
    ld.routes[("GET", "/sessions")] = {"total": 1, "items": [{"id": SID, "uid": UID, "display_name": "Photo indexer"}]}
    ld.routes[("GET", "/photos-lrc/index/lookup")] = {"items": [{"path": "E:/Photos/a.jpg"}]}
    ld.routes[("GET", "/pm/work/AGENT-649")] = {"work": {"id": "00030101-a2c8-8ce1-95e1-a9197243baf5", "code": "AGENT-649", "display_name": "Wire LD"}}
    ld.routes[("GET", "/pm/work")] = {"items": [
        {"id": "w1", "code": "AGENT-649", "type": "task", "path": "Agentic Platform > Harness > Wire LD", "status": "active", "work_state": "active", "assignee": "infra-ops"}
    ]}

    init = mcp_server.mcp_respond("initialize", {"protocolVersion": "2025-03-26"}, api=ld.url)
    assert init["serverInfo"]["name"] == "linked-data"
    assert init["protocolVersion"] == "2025-03-26"
    assert "pm_task_search" in init["instructions"]

    listed = mcp_server.mcp_respond("tools/list", {}, api=ld.url)
    names = {t["name"] for t in listed["tools"]}
    assert {"ld_api_discover", "ld_api_get", "ld_api_call", "ld_fs_search", "ld_fs_browse",
            "ld_text_search", "ld_sessions_list", "ld_session_get", "ld_photos_lookup",
            "ld_record_get", "ld_entity_get", "pm_project_list", "pm_task_search",
            "pm_task_get", "pm_task_create", "pm_task_update", "pm_session_link", "pm_file_link"} <= names

    def call(name: str, arguments: dict) -> dict:
        resp = mcp_server.mcp_respond("tools/call", {"name": name, "arguments": arguments}, api=ld.url)
        assert resp["isError"] is False, resp
        return json.loads(resp["content"][0]["text"])

    assert call("ld_api_discover", {"q": "search"})["returned"] == 2
    assert call("ld_fs_search", {"q": "README"})["total"] == 1
    assert call("ld_text_search", {"q": "photo"})["total"] == 1
    assert call("ld_sessions_list", {"q": "photo"})["total"] == 1
    assert call("ld_photos_lookup", {"path_like": "a.jpg"})["items"][0]["path"] == "E:/Photos/a.jpg"
    assert call("ld_record_get", {"record_id": "agent-649"})["work"]["code"] == "AGENT-649"
    assert call("pm_task_search", {"q": "Wire LD", "include_proposed": False})["items"][0]["code"] == "AGENT-649"
    assert call("pm_task_get", {"work_id": "agent-649"})["work"]["code"] == "AGENT-649"


def test_mcp_write_guardrails_block_by_alex_delete_and_alex_only_paths(ld):
    for bad_args in (
        {"method": "DELETE", "path": "/pm/work/AGENT-649", "who": "agent/agy"},
        {"method": "POST", "path": "/pm/work", "body": {"title": "x", "byAlex": True}, "who": "agent/agy"},
        {"method": "POST", "path": "/pm/work", "body": {"title": "x", "meta": {"by_alex": True}}, "who": "agent/agy"},
        {"method": "POST", "path": "/pm/work", "body": {"title": "x"}, "who": "alex"},
        {"method": "POST", "path": "/quick-review/decide", "body": {}, "who": "agent/agy"},
        {"method": "POST", "path": "/../secret", "body": {}, "who": "agent/agy"},
    ):
        resp = mcp_server.mcp_respond("tools/call", {"name": "ld_api_call", "arguments": bad_args}, api=ld.url)
        assert resp["isError"] is True, bad_args
    assert ld.calls == []


def test_mcp_stdio_entrypoint_fast_and_jsonrpc_compliant(tmp_path, ld):
    ld.routes[("GET", "/pm/work/AGENT-649")] = {"work": {"id": "w1", "code": "AGENT-649", "display_name": "Wire LD"}}
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pm_task_get", "arguments": {"work_id": "AGENT-649"}}},
    ]
    payload = "".join(json.dumps(r) + "\n" for r in requests)
    env = {**os.environ, "PYTHONPATH": REPO_ROOT, "LD_API": ld.url, "LD_TASK_STATE_DIR": str(tmp_path)}
    proc = subprocess.run(
        [sys.executable, "-m", "statusline", "mcp"],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    assert [ln["id"] for ln in lines] == [1, 2, 3]
    assert lines[0]["result"]["serverInfo"]["name"] == "linked-data"
    assert len(lines[1]["result"]["tools"]) >= 18
    assert json.loads(lines[2]["result"]["content"][0]["text"])["work"]["code"] == "AGENT-649"


def test_hook_context_surfaces_sequential_codes_search_first_and_linked_data_mcp():
    cat = {
        "containers": [{"id": "00030101-0000-0000-0000-000000000001", "code": "AGENT-1", "type": "project", "path": "Agentic Platform > Harness"}],
        "open_tasks": [{"id": "00030101-0000-0000-0000-000000000002", "code": "AGENT-649", "path": "Agentic Platform > Harness > Wire LD", "work_state": "active", "assignee": "infra-ops"}],
    }
    unbound = hook.context_text(
        session_uid=UID, session_id=SID, harness="agy", tasks=[], cat=cat,
        topic_switch=False, agent=None, items=[], assigned=[], current=None,
    )
    assert "[project] AGENT-1  Agentic Platform > Harness" in unbound
    assert "AGENT-649 [active | infra-ops]  Agentic Platform > Harness > Wire LD" in unbound
    assert "00030101-0000-0000-0000-000000000001" not in unbound
    assert "00030101-0000-0000-0000-000000000002" not in unbound
    assert 'search "<keywords>" --include-proposed' in unbound
    assert "pm_task_search" in unbound
    assert "linked-data" in unbound
    assert "MCP United" not in unbound

    bound = hook.context_text(
        session_uid=UID, session_id=SID, harness="agy",
        tasks=[{"id": "00030101-0000-0000-0000-000000000002", "code": "AGENT-649", "path": "Agentic Platform > Harness > Wire LD", "work_state": "active"}],
        cat=cat, topic_switch=False, agent=None, items=[], assigned=[],
        current={"id": "00030101-0000-0000-0000-000000000002", "code": "AGENT-649", "path": "Agentic Platform > Harness > Wire LD"},
    )
    assert "- AGENT-649: Agentic Platform > Harness > Wire LD (work_state=active)" in bound
    assert "MCP United" not in bound
    assert "pm_task_search" in bound
