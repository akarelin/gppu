"""Tests for unified statusline Antigravity (`--agy`) and Codex MCP (`--codex-mcp`) modes."""

from __future__ import annotations

import io
import json
import re
import time

import pytest

from statusline import agy, codex, ld_task, quota_push, status_line


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _write_state(tmp_path, sessions: dict) -> None:
    (tmp_path / "task_state.json").write_text(
        json.dumps({"sessions": sessions}), encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    monkeypatch.delenv("LD_API", raising=False)
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "_sl_cache"))
    monkeypatch.setattr(ld_task, "glob", lambda _key: None)
    monkeypatch.setattr(quota_push, "AGY_DAEMON", tmp_path / "agy-daemon")  # .. never this host's Antigravity hub


def test_agy_bound_parallel_ignored_unbound_and_unknown_kind(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(agy, "_get_git", lambda _cwd: {})
    monkeypatch.setattr(agy, "_get_ov", lambda _sid: {})
    monkeypatch.setattr(ld_task, "_fetch_work_detail", lambda _wid, timeout=0.6: {})
    monkeypatch.setattr(agy.socket, "gethostname", lambda: "dev-host")
    now = time.time()
    _write_state(
        tmp_path,
        {
            "s-bound": {
                "last_checked_at": now,
                "active_work_id": "t2",
                "active_work_ids": ["t2", "t3"],
                "tasks": [
                    {"id": "t1", "path": "Platform > Old", "work_state": "completed", "kind": "chore"},
                    {"id": "t2", "path": "Project Alpha > Tracker > Fix UI", "work_state": "active", "kind": "problem"},
                    {"id": "t3", "path": "Project Alpha > Feature", "title": "Feature sibling", "work_state": "active", "kind": "feature"},
                    {"id": "t4", "path": "Project Alpha > Stale task", "work_state": "active", "kind": "feature"},
                ],
            },
            "s-ignored": {
                "last_checked_at": now,
                "ignored": True,
                "tasks": [{"id": "t1", "path": "Project Alpha > Ignored", "work_state": "active", "kind": "feature"}],
            },
            "s-unknown-kind": {
                "last_checked_at": now,
                "active_work_id": "t1",
                "tasks": [{"id": "t1", "path": "Project Alpha > Custom", "work_state": "active", "kind": "custom"}],
            },
        },
    )

    bound_lines = _plain(agy.format_agy_line({"session_id": "s-bound", "terminal_width": 160})).splitlines()
    assert len(bound_lines) == 2
    assert "dev-host" in bound_lines[0]
    assert "🐛 Project Alpha › Tracker · Fix UI" in bound_lines[1]
    assert "+2 (Feature sibling)" in bound_lines[1]  # .. t3 from active_work_ids, then the open linked t4

    by_conv = _plain(agy.format_agy_line({"conversation_id": "s-bound", "terminal_width": 160}))
    assert "🐛 Project Alpha › Tracker · Fix UI" in by_conv

    ignored_lines = _plain(agy.format_agy_line({"session_id": "s-ignored", "cwd": str(tmp_path)})).splitlines()
    assert len(ignored_lines) == 2
    assert "dev-host" in ignored_lines[0]
    assert "○ LD ignored" in ignored_lines[1]

    unknown_lines = _plain(agy.format_agy_line({"session_id": "s-unknown-kind", "terminal_width": 160})).splitlines()
    assert "🎯 Project Alpha · Custom·custom" in unknown_lines[1]

    monkeypatch.setattr(ld_task, "_fetch_from_api", lambda _sid, **kw: {})
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())
    unbound_lines = _plain(agy.format_agy_line({
        "session_id": "s-missing",
        "cwd": str(tmp_path),
        "conversation_title": "Investigate status bar",
        "terminal_width": 160,
    })).splitlines()
    assert "dev-host" in unbound_lines[0]
    assert "○ No task" in unbound_lines[1]
    assert "LD unbound" not in unbound_lines[1]
    assert "💬 Investigate status bar" in unbound_lines[1]


def test_agy_wide_telemetry_self_harness_suppression_and_narrow_width(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        agy,
        "_get_git",
        lambda _cwd: {
            "branch": "main",
            "dirty": True,
            "ahead": 2,
            "behind": 0,
            "stash": 1,
            "remotes": [("origin", "org/demo-repo")],
        },
    )
    monkeypatch.setattr(
        agy,
        "_get_ov",
        lambda _sid: {"health": "ok", "latency_ms": 42, "recall": {"reason": "ok", "count": 5, "top_score": 0.76}},
    )
    monkeypatch.setattr(
        ld_task,
        "_fetch_work_detail",
        lambda _wid, timeout=0.6: {
            "path": "Platform > Infra > Tooling > Track release build numbers across services",
            "title": "Track release build numbers across services",
            "work_state": "active",
            "assignee": "Antigravity",
            "assignee_type": "agent",
            "axes": ["Core"],
            "changed_files": 4,
            "total_files": 6,
            "total_sessions": 2,
        },
    )
    monkeypatch.setattr(agy.socket, "gethostname", lambda: "dev-host")
    now = time.time()
    _write_state(
        tmp_path,
        {
            "s-wide": {
                "last_checked_at": now,
                "active_work_id": "w1",
                "active_work_ids": ["w1", "w2"],
                "tasks": [
                    {
                        "id": "w1",
                        "title": "Track release build numbers across services",
                        "path": "Track release build numbers across services",
                        "work_state": "active",
                        "kind": "feature",
                    },
                    {"id": "w2", "path": "Project Alpha > Sibling", "title": "Sibling task", "work_state": "active", "kind": "chore"},
                ],
            }
        },
    )

    payload = {
        "session_id": "s-wide",
        "workspace": {"project_dir": "/work/demo-repo", "current_dir": "/work/demo-repo"},
        "context_window": {
            "total_input_tokens": 88244,
            "total_output_tokens": 61074,
            "current_usage": {"cache_read_input_tokens": 20857},
        },
        "subagents": [{"name": "research", "status": "running"}, {"name": "helper", "status": "completed"}],
        "task_count": 1,
        "artifact_count": 2,
        "cost": {"total_usd": 0.42},
        "terminal_width": 220,
    }
    wide_lines = _plain(agy.format_agy_line(payload)).splitlines()
    assert len(wide_lines) == 2
    row1, row2 = wide_lines
    assert "✦ dev-host | 📂 /work | org/demo-repo:main *↑2≡1" in row1
    assert "↓88.2k ↑61.1k r:20.9k" in row1
    assert "👥 1/2" not in row1 and "📦 2" not in row1 and "⚙️ 1" not in row1
    assert "🧠 .76 ↩ 5 ⚡ 42ms" in row1

    assert "✨ Platform › Infra › Tooling · Track release build numbers across services" in row2
    assert "Antigravity" not in row2
    assert "📄 4/6" in row2
    assert "💬 2s" in row2
    assert "🏷️ Core" in row2
    assert "+1 (Sibling task)" in row2

    monkeypatch.setattr(
        ld_task,
        "_fetch_work_detail",
        lambda _wid, timeout=0.6: {
            "path": "Platform > Tracker > Pin favorite entities",
            "title": "Pin favorite entities",
            "work_state": "active",
            "assignee": "Reviewer",
            "assignee_type": "human",
            "waiting_on": "Review view",
        },
    )
    human_row2 = _plain(agy.format_agy_line(payload)).splitlines()[1]
    assert "👤 Reviewer ⏳ Review view" in human_row2

    narrow_payload = {**payload, "terminal_width": 75}
    narrow_lines = agy.format_agy_line(narrow_payload).splitlines()
    assert len(narrow_lines) == 2
    assert agy._visible_len(narrow_lines[0]) <= 75
    assert agy._visible_len(narrow_lines[1]) <= 75
    assert "org/demo-repo:main *↑2≡1" in _plain(narrow_lines[0])


def test_codex_mcp_handshake_and_ui_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(codex.socket, "gethostname", lambda: "dev-host")
    now = time.time()
    _write_state(
        tmp_path,
        {
            "cx-thread-1": {
                "last_checked_at": now,
                "active_work_id": "w1",
                "active_work_ids": ["w1", "w2"],
                "tasks": [
                    {"id": "w1", "path": "Platform > Tooling > Status line", "work_state": "active", "kind": "feature"},
                    {"id": "w2", "path": "Project Alpha > Parallel", "work_state": "active", "kind": "chore"},
                ],
            }
        },
    )

    init = codex.mcp_respond("initialize", {})
    assert init["serverInfo"]["name"] == "ld-statusline"

    tools = codex.mcp_respond("tools/list", {})
    entrypoints = tools["tools"][0]["_meta"]["openai/ui"]["entrypoints"]
    assert entrypoints == [{"type": "statusline", "resourceUri": "ui://ld-statusline/footer"}]

    read_res = codex.mcp_respond(
        "resources/read",
        {
            "uri": "ui://ld-statusline/footer",
            "_meta": {
                "com.openai/codex-statusline-state": {
                    "account": {
                        "workspace": {"headline": "Personal"},
                        "rate_limits": [
                            {
                                "limit_id": "codex",
                                "secondary_limit": {
                                    "used_percent": 20,
                                    "resets_at": time.time() + 72 * 3600,
                                },
                            }
                        ],
                    },
                    "thread": {
                        "id": "cx-thread-1",
                        "name": "Wire unified statusline in Codex",
                        "model": {"display_name": "gpt-test", "reasoning_level": "max"},
                        "workspace": {"cwd": "/work/repo"},
                        "usage": {"context": {"used_percentage": 42}},
                    },
                }
            },
        },
    )

    tree = json.loads(read_res["contents"][0]["text"])
    rendered_json = json.dumps(tree, ensure_ascii=False)
    assert "✨ Platform" in rendered_json
    assert " +1" in rendered_json
    assert "gpt-test (max)" in rendered_json
    assert "ctx 42%" in rendered_json
    assert '"80%"' in rendered_json
    assert "Personal" in rendered_json


def test_main_dispatches_agy_and_codex_mcp_flags(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(agy, "_get_git", lambda _cwd: {})
    monkeypatch.setattr(agy, "_get_ov", lambda _sid: {})
    monkeypatch.setattr(ld_task, "_fetch_work_detail", lambda _wid, timeout=0.6: {})
    monkeypatch.setattr(agy.socket, "gethostname", lambda: "dev-host")
    _write_state(
        tmp_path,
        {
            "s-cli": {
                "last_checked_at": time.time(),
                "active_work_id": "w1",
                "tasks": [{"id": "w1", "path": "Platform > CLI > Unified binary", "work_state": "in_progress", "kind": "feature"}],
            }
        },
    )

    monkeypatch.setattr(agy.sys, "stdin", io.StringIO(json.dumps({"session_id": "s-cli", "terminal_width": 140})))
    status_line.main(["--agy"])
    out_agy = _plain(capsys.readouterr().out)
    assert "✨ Platform › CLI · Unified binary" in out_agy

    req = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}}) + "\n"
    monkeypatch.setattr(codex.sys, "stdin", type("_Buf", (), {"buffer": io.BytesIO(req.encode("utf-8"))})())
    status_line.main(["--codex-mcp"])
    reply = json.loads(capsys.readouterr().out.strip())
    assert reply["id"] == 7
    assert reply["result"]["serverInfo"]["name"] == "ld-statusline"


def test_agy_and_codex_persistent_agent_identity_and_delegated_arrow(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(agy, "_get_git", lambda _cwd: {})
    monkeypatch.setattr(agy, "_get_ov", lambda _sid: {})
    monkeypatch.setattr(ld_task, "_fetch_work_detail", lambda _wid, timeout=0.6: {})
    monkeypatch.setattr(agy.socket, "gethostname", lambda: "dev-host")
    monkeypatch.setattr(codex.socket, "gethostname", lambda: "dev-host")

    now = time.time()
    _write_state(
        tmp_path,
        {
            "s-agent-idle": {
                "last_checked_at": now,
                "agent_slug": "coordinator",
                "assigned_tasks": [{"id": "w-queued", "title": "Queued item", "work_state": "planned"}],
                "active_work_id": None,
                "current_work": None,
                "tasks": [
                    {
                        "id": "w-delegated",
                        "title": "Delegated worker item",
                        "path": "Platform > Core > Delegated worker item",
                        "work_state": "in_progress",
                        "kind": "problem",
                        "assignee": "worker-dev",
                        "assignee_type": "agent",
                    }
                ],
            },
            "s-agent-own": {
                "last_checked_at": now,
                "agent_slug": "planner-pm",
                "active_work_id": "w-own",
                "current_work": {
                    "id": "w-own",
                    "title": "Plan quarterly milestones",
                    "work_path": "Platform > Roadmap > Plan quarterly milestones",
                    "work_state": "in_progress",
                    "work_kind": "plan",
                    "assignee": "planner-pm",
                    "assignee_type": "agent",
                },
            },
            "s-agent-delegated": {
                "last_checked_at": now,
                "agent_slug": "planner-pm",
                "active_work_id": "w-del",
                "current_work": {
                    "id": "w-del",
                    "title": "Ship durable queue",
                    "work_path": "Platform > Queue > Ship durable queue",
                    "work_state": "active",
                    "work_kind": "problem",
                    "assignee": "worker-dev",
                    "assignee_type": "agent",
                },
            },
            "s-agent-human": {
                "last_checked_at": now,
                "agent_slug": "planner-pm",
                "active_work_id": "w-hum",
                "current_work": {
                    "id": "w-hum",
                    "title": "Approve design spec",
                    "work_path": "Platform > Specs > Approve design spec",
                    "work_state": "active",
                    "work_kind": "plan",
                    "assignee": "Reviewer",
                    "assignee_type": "human",
                    "waiting_on": "Sign-off",
                },
            },
            "s-regular-other-agent": {
                "last_checked_at": now,
                "active_work_id": "w-ops",
                "current_work": {
                    "id": "w-ops",
                    "title": "Rotate service certificates",
                    "work_path": "Infra > Security > Rotate service certificates",
                    "work_state": "active",
                    "work_kind": "chore",
                    "assignee": "ops-bot",
                    "assignee_type": "agent",
                },
            },
        },
    )

    # 1. Persistent agent without a bound task displays its identity on Row 1 (and conv title on Row 2 if present), never idle/queued/unbound.
    idle_lines = _plain(agy.format_agy_line({"session_id": "s-agent-idle", "terminal_width": 140})).splitlines()
    assert idle_lines[0].startswith("🤖 coordinator ✦ dev-host")
    assert "idle" not in "\n".join(idle_lines) and "queued" not in "\n".join(idle_lines)
    assert "worker-dev" not in "\n".join(idle_lines) and "LD unbound" not in "\n".join(idle_lines)

    titled_lines = _plain(agy.format_agy_line({
        "session_id": "s-agent-idle",
        "conversation_title": "Triage weekly quota bugs",
        "terminal_width": 140,
    })).splitlines()
    assert titled_lines[0].startswith("🤖 coordinator ✦ dev-host")
    assert titled_lines[1] == "💬 Triage weekly quota bugs"
    assert "idle" not in "\n".join(titled_lines) and "queued" not in "\n".join(titled_lines) and "unbound" not in "\n".join(titled_lines)

    # 2. Persistent agent on its own task displays role icon + full slug on Row 1 without duplicating assignee on Row 2.
    own_lines = _plain(agy.format_agy_line({"session_id": "s-agent-own", "terminal_width": 160})).splitlines()
    assert own_lines[0].startswith("📋 planner-pm ✦ dev-host")
    assert own_lines[1].startswith("📐 Platform › Roadmap · Plan quarterly milestones")
    assert "planner-pm" not in own_lines[1]

    # 3. Persistent agent viewing a task assigned to another agent renders `→ worker-dev` text+arrow on Row 2.
    del_lines = _plain(agy.format_agy_line({"session_id": "s-agent-delegated", "terminal_width": 160})).splitlines()
    assert del_lines[0].startswith("📋 planner-pm ✦ dev-host")
    assert del_lines[1].startswith("🐛 Platform › Queue · Ship durable queue")
    assert "→ worker-dev" in del_lines[1]
    assert "🤖 worker-dev" not in del_lines[1]

    # 4. Persistent agent viewing a human-assigned task renders → 👤 Reviewer on Row 2.
    hum_lines = _plain(agy.format_agy_line({"session_id": "s-agent-human", "terminal_width": 160})).splitlines()
    assert hum_lines[0].startswith("📋 planner-pm ✦ dev-host")
    assert "→ 👤 Reviewer ⏳ Sign-off" in hum_lines[1]

    # 5. Regular non-agent session viewing a task owned by another agent renders → ops-bot.
    reg_row2 = _plain(agy.format_agy_line({"session_id": "s-regular-other-agent", "terminal_width": 160})).splitlines()[1]
    assert "→ ops-bot" in reg_row2

    # 6. Narrow terminal preserves persistent agent identity on Row 1 and task on Row 2 within budget.
    narrow_lines = agy.format_agy_line({"session_id": "s-agent-delegated", "terminal_width": 75}).splitlines()
    assert agy._visible_len(narrow_lines[0]) <= 75 and agy._visible_len(narrow_lines[1]) <= 75
    assert "📋 planner-pm" in _plain(narrow_lines[0])
    assert "Ship durable queue" in _plain(narrow_lines[1])

    # 7. Codex MCP mode renders role icon + full slug + ◎ host and `→ worker-dev` cleanly.
    cx_del = json.dumps(
        codex.render_codex({"thread": {"id": "s-agent-delegated", "model": {"display_name": "gpt-test"}}}),
        ensure_ascii=False,
    )
    assert "📋 planner-pm ◎ dev-host" in cx_del
    assert "🐛 Platform" in cx_del
    assert " → worker-dev" in cx_del

    cx_idle = json.dumps(
        codex.render_codex({"thread": {"id": "s-agent-idle", "model": {"display_name": "gpt-test"}}}),
        ensure_ascii=False,
    )
    assert "🤖 coordinator ◎ dev-host" in cx_idle
    assert "idle" not in cx_idle and "queued" not in cx_idle
    assert "Delegated" not in cx_idle


def test_agy_narrow_width_65_exact_4_slots_limit_first_and_icon_only_states(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        agy,
        "_get_git",
        lambda _cwd: {
            "branch": "master",
            "dirty": True,
            "behind": 53,
            "repo_root": "/home/alex/RAN",
            "remotes": [("origin", "akarelin/RAN")],
        },
    )
    monkeypatch.setattr(agy, "_get_ov", lambda _sid: {})
    monkeypatch.setattr(agy.socket, "gethostname", lambda: "five")
    monkeypatch.setattr(
        agy,
        "quota_eta",
        lambda _p: {
            "text": "⏳ 23h/5d!!",
            "formatted": "⏳ \x1b[38;5;214;1m23h\x1b[0m\x1b[38;5;244m/5d\x1b[0m\x1b[38;5;196;1m!!\x1b[0m",
            "ansi": "38;5;214;1",
            "urgency": "orange",
            "window_label": "7d",
            "hits_floor": True,
        },
    )

    now = time.time()
    _write_state(
        tmp_path,
        {
            "s-architect": {
                "last_checked_at": now,
                "agent_slug": "architect",
                "active_work_id": "w-arch",
                "active_work_ids": ["w-arch", "w-s1", "w-s2", "w-s3"],
                "current_work": {
                    "id": "w-arch",
                    "title": "Narrow statusline drops task",
                    "work_path": "Agentic Platform > Project Manager > Narrow statusline drops task",
                    "work_state": "blocked",
                    "blocker_reason": "Waiting on upstream firewall rule approval",
                    "work_kind": "problem",
                    "assignee": "ld-dev",
                    "assignee_type": "agent",
                    "changed_files": 354,
                    "total_files": 355,
                    "total_sessions": 14,
                    "child_count": 18,
                    "axes": ["Core", "UX"],
                },
                "tasks": [
                    {"id": "w-s1", "title": "Sibling one", "path": "Agentic Platform > Sibling one", "work_state": "active"},
                    {"id": "w-s2", "title": "Sibling two", "path": "Agentic Platform > Sibling two", "work_state": "active"},
                    {"id": "w-s3", "title": "Sibling three", "path": "Agentic Platform > Sibling three", "work_state": "active"},
                ],
            },
            "s-ld-pm": {
                "last_checked_at": now,
                "agent_slug": "ld-pm",
                "active_work_id": "w-pm",
                "active_work_ids": ["w-pm", "w-p1", "w-p2", "w-p3"],
                "current_work": {
                    "id": "w-pm",
                    "title": "Verify Wave 4D live checks",
                    "work_path": "Linked Data > Verify Wave 4D live checks",
                    "work_state": "suspended",
                    "work_kind": "chore",
                    "assignee": "ld-pm",
                    "assignee_type": "agent",
                    "changed_files": 354,
                    "total_files": 355,
                    "total_sessions": 14,
                    "child_count": 18,
                },
                "tasks": [
                    {"id": "w-p1", "title": "P1", "path": "Linked Data > P1", "work_state": "active"},
                    {"id": "w-p2", "title": "P2", "path": "Linked Data > P2", "work_state": "active"},
                    {"id": "w-p3", "title": "P3", "path": "Linked Data > P3", "work_state": "active"},
                ],
            },
        },
    )
    monkeypatch.setattr(ld_task, "_fetch_work_detail", lambda _wid, timeout=0.6: {})

    # 1. Architect on five at width=65: Row 1 has `🏛️ architect ✦ five | 📂 ~ | RAN:master *↓53` (bright cyan bold agent, no ⑂);
    #    Row 2 starts with `⏳ 23h/5d!! | `, keeps full title + icon-only `⛔` + `→ ld-dev`, drops vanity counts.
    arch_lines = agy.format_agy_line({"session_id": "s-architect", "cwd": "/home/alex/RAN", "terminal_width": 65}).splitlines()
    assert len(arch_lines) == 2
    assert agy._visible_len(arch_lines[0]) <= 65
    assert agy._visible_len(arch_lines[1]) <= 65
    assert "\x1b[38;5;87;1m🏛️ architect\x1b[0m" in arch_lines[0]
    row1_arch, row2_arch = _plain(arch_lines[0]), _plain(arch_lines[1])
    assert row1_arch == "🏛️ architect ✦ five | 📂 ~ | RAN:master *↓53"
    assert row2_arch.startswith("⏳ 23h/5d!! | ")
    assert "Narrow statusline drops task" in row2_arch
    assert "⛔" in row2_arch and "⛔ blocked" not in row2_arch
    assert "→ ld-dev" in row2_arch
    assert "📄 354/355" not in row2_arch
    assert "Agentic Platform" not in row2_arch

    # 2. ld-pm on trix inside git subfolder at width=65: Row 1 has `📋 ld-pm ✦ trix | 📂 ~/CRAP/ld | CRAP:master *≡1`;
    #    Row 2 starts with limit, keeps full title + icon-only `⏸`, drops vanity counts.
    monkeypatch.setattr(agy.socket, "gethostname", lambda: "trix")
    monkeypatch.setattr(
        agy,
        "_get_git",
        lambda _cwd: {
            "branch": "master",
            "dirty": True,
            "stash": 1,
            "repo_root": "/home/alex/CRAP",
            "remotes": [("origin", "akarelin/CRAP")],
        },
    )
    pm_lines = agy.format_agy_line({"session_id": "s-ld-pm", "cwd": "/home/alex/CRAP/ld", "terminal_width": 65}).splitlines()
    assert len(pm_lines) == 2
    assert agy._visible_len(pm_lines[0]) <= 65
    assert agy._visible_len(pm_lines[1]) <= 65
    row1_pm, row2_pm = _plain(pm_lines[0]), _plain(pm_lines[1])
    assert row1_pm == "📋 ld-pm ✦ trix | 📂 ~/CRAP/ld | CRAP:master *≡1"
    assert row2_pm.startswith("⏳ 23h/5d!! | ")
    assert "Verify Wave 4D live checks" in row2_pm
    assert "⏸" in row2_pm and "paused" not in row2_pm
    assert "📄 354/355" not in row2_pm

    # 3. Outside any git repo: folder is bright white (38;5;255), repo segment skipped cleanly (no empty '|').
    monkeypatch.setattr(agy, "_get_git", lambda _cwd: {})
    monkeypatch.setattr(agy.socket, "gethostname", lambda: "alex-pc")
    nogit_raw = agy.format_agy_line({"session_id": "s-architect", "cwd": "/home/alex/scratch", "terminal_width": 65}).splitlines()[0]
    assert "\x1b[38;5;255m📂 ~/scratch\x1b[0m" in nogit_raw
    assert _plain(nogit_raw) == "🏛️ architect ✦ alex-pc | 📂 ~/scratch"

    # 4. AGY transcript.jsonl incremental stats parity (🐯 / 🤖 / top_tools incl. 👥 / 🕐)
    brain = tmp_path / "brain"
    log_dir = brain / "s-architect" / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    transcript = log_dir / "transcript.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"type": "USER_INPUT", "created_at": "2026-12-24T22:00:00Z", "content": "hi"},
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-24T22:01:00Z",
                    "tool_calls": [
                        {"name": "run_command"},
                        {"name": "run_command"},
                        {"name": "read_file"},
                        {"name": "edit_file"},
                        {"name": "invoke_subagent"},
                    ],
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain))
    wide_row1 = _plain(
        agy.format_agy_line({"session_id": "s-architect", "cwd": "/home/alex/scratch", "terminal_width": 160})
    ).splitlines()[0]
    assert "🐯 1 🤖 1" in wide_row1
    assert "❯ 2" in wide_row1 and "📖 1" in wide_row1 and "✏️ 1" in wide_row1 and "👥 1" in wide_row1
    assert "🕐 " in wide_row1

    # 5. Progressive prefix shortening: Epic › Project · Title -> Project · Title -> Title before truncating title.
    sample = {
        "path_epic": "Agentic Platform",
        "project": "Status Bar",
        "title": "Narrow statusline drops task",
        "kind_icon": "🐛",
    }
    assert _plain(agy._fmt_ld_task(sample, 80)) == "🐛 Agentic Platform › Status Bar · Narrow statusline drops task"
    assert _plain(agy._fmt_ld_task(sample, 48)) == "🐛 Status Bar · Narrow statusline drops task"
    assert _plain(agy._fmt_ld_task(sample, 36)) == "🐛 Narrow statusline drops task"
    assert _plain(agy._fmt_ld_task(sample, 24)).startswith("🐛 Narrow statusline")
    assert "Agentic Platform" not in _plain(agy._fmt_ld_task(sample, 24))
