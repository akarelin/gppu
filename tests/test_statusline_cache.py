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
