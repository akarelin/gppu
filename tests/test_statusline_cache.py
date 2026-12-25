"""Transcript parsing: what counts as a user turn."""

import json

from statusline.cache import _is_user_prompt, _parse_from_offset, _read_session


def test_tool_results_are_not_user_turns():
    assert _is_user_prompt({"content": "update the statusline"})
    assert _is_user_prompt({"content": [{"type": "text", "text": "hi"}]})
    assert not _is_user_prompt({"content": [{"type": "tool_result", "content": "ok"}]})
    assert not _is_user_prompt({"content": ""})
    assert not _is_user_prompt(None)


def test_parse_counts_prompts_not_tool_traffic(tmp_path):
    entries = [
        {"type": "user", "isMeta": True, "version": "2.1.0", "cwd": "/x",
         "message": {"content": "<meta>"}},
        {"type": "user", "message": {"content": "first question"}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "..."}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "..."}]}},
        {"type": "user", "message": {"content": [{"type": "text", "text": "second question"}]}},
    ]
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")

    tools, counts, meta, offset = _parse_from_offset(str(path), 0)
    assert counts["user"] == 2
    assert counts["assistant"] == 2
    assert tools == {"Read": 2}
    assert meta["version"] == "2.1.0"
    assert offset > 0


def test_parse_counts_server_tool_use_blocks(tmp_path):
    entries = [
        {"type": "assistant", "message": {"content": [
            {"type": "server_tool_use", "name": "advisor"},
            {"type": "tool_use", "name": "ReadNotifications"},
        ]}},
    ]
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")

    tools, counts, _, _ = _parse_from_offset(str(path), 0)
    assert counts["assistant"] == 1
    assert tools == {"advisor": 1, "ReadNotifications": 1}


def test_a_line_being_written_is_read_next_time(tmp_path):
    done = {"type": "user", "message": {"content": "first question"}}
    partial = json.dumps({"type": "user", "message": {"content": "second question"}})
    path = tmp_path / "t.jsonl"
    path.write_bytes((json.dumps(done) + "\n" + partial[:20]).encode())

    _, counts, _, offset = _parse_from_offset(str(path), 0)
    assert counts["user"] == 1
    assert offset == len(json.dumps(done)) + 1

    path.write_bytes((json.dumps(done) + "\n" + partial + "\n").encode())
    _, counts, _, end = _parse_from_offset(str(path), offset)
    assert counts["user"] == 1
    assert end == path.stat().st_size


def test_a_rewritten_smaller_file_is_read_from_the_start(tmp_path):
    line = json.dumps({"type": "user", "message": {"content": "question"}}) + "\n"
    path = tmp_path / "t.jsonl"
    path.write_bytes((line * 3).encode())
    _, counts, *_ = _read_session(str(path))
    assert counts["user"] == 3

    path.write_bytes((line).encode())
    _, counts, *_ = _read_session(str(path))
    assert counts["user"] == 1


def test_cache_set_cleans_up_temp_file_on_replace_permission_error(tmp_path, monkeypatch):
    from statusline import cache as cache_mod

    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(cache_mod.os, "replace", lambda _src, _dst: (_ for _ in ()).throw(PermissionError("locked")))
    monkeypatch.setattr(cache_mod.time, "sleep", lambda _s: None)

    cache_mod._cache_set("k-locked", {"ok": True}, ttl=60)
    assert list(tmp_path.glob("*.tmp")) == []


def test_parse_agy_transcript_incrementally_and_classifies_skill_reads(tmp_path):
    from statusline.templates import format_top_tools, tool_icon

    first_batch = [
        {"type": "USER_INPUT", "created_at": "2026-12-24T20:00:00Z", "content": "start"},
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-24T20:01:00Z",
            "tool_calls": [
                {"name": "default_api:run_command", "args": {"CommandLine": "ls"}},
                {"name": "read_file", "args": {"Path": '"/home/alex/.gemini/config/skills/pm/SKILL.md"'}},
                {"name": "view_file", "args": {"AbsolutePath": "'/home/alex/RAN/Skills/gppu/skill.md'"}},
                {"name": "read_file", "args": {"Path": "/home/alex/gppu/statusline/agy.py"}},
                {"name": "mcp_github_list_prs", "args": {}},
                {"name": "mcp__d26__query", "args": {}},
            ],
        },
    ]
    path = tmp_path / "transcript.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in first_batch), encoding="utf-8")

    tools, counts, meta, offset = _parse_from_offset(str(path), 0)
    assert counts["user"] == 1 and counts["assistant"] == 1
    assert meta["first_ts"] == "2026-12-24T20:00:00Z"
    assert tools == {
        "run_command": 1,
        "Skill": 2,
        "read_file": 1,
        "mcp_github_list_prs": 1,
        "mcp__d26__query": 1,
    }

    # Incremental second append reads only new bytes from `offset`
    second = {"type": "PLANNER_RESPONSE", "created_at": "2026-12-24T20:02:00Z", "tool_calls": [{"name": "edit_file"}]}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(second) + "\n")
    tools2, counts2, _, offset2 = _parse_from_offset(str(path), offset)
    assert offset2 > offset and counts2["assistant"] == 1 and tools2 == {"edit_file": 1}

    # Every AGY CLI, AGY IDE, Codex, and MCP tool resolves to an icon (never raw text)
    catalog = [
        "run_command", "command_status", "send_command_input", "read_terminal", "exec_command", "shell_command", "write_stdin",
        "read_file", "view_file", "view_file_outline", "view_code_item", "view_image",
        "edit_file", "replace_file_content", "multi_replace_file_content", "apply_patch",
        "write_file", "write_to_file", "delete_file", "move_file",
        "list_dir", "find_by_name", "grep_search",
        "search_web", "read_url_content", "browser_subagent",
        "invoke_subagent", "manage_subagents", "define_subagent", "swarm",
        "spawn_agent", "send_input", "wait_agent", "close_agent", "wait",
        "send_message", "notify_user", "post_message", "read_board",
        "ask_question", "request_user_input",
        "update_steps", "update_focus", "manage_task", "task_boundary", "update_plan",
        "enter_plan_mode", "exit_plan_mode", "schedule", "run_workflow", "generate_image",
        "default_api:run_command", "mcp_foo_bar", "mcp__srv__tool",
    ]
    for name in catalog:
        resolved = tool_icon(name)
        assert resolved != name.removeprefix("default_api:"), f"Unmapped tool icon: {name}"

    # ANSI parity with Claude Code `_ftop_tools`: ❯ white-on-black, counts in GRAY3 (38;5;244)
    from statusline.status_line import _ftop_tools
    from collections import Counter

    c = Counter({"run_command": 3, "Skill": 2, "mcp_x": 4})
    rendered = format_top_tools(c, limit=8)
    assert rendered == _ftop_tools(c, 8)
    assert "\x1b[38;5;15;48;5;0m❯\x1b[0m \x1b[38;5;244m3\x1b[0m" in rendered
    assert "🔌 \x1b[38;5;244m4\x1b[0m" in rendered
    assert "🎓 \x1b[38;5;244m2\x1b[0m" in rendered
