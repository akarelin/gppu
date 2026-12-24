"""`statusline clean`: which finished local sessions count as nobody-typed-in, the dry-run report, and the archive move."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from statusline import clean

U = [f"{n}1111111-2222-4333-8444-555555555555" for n in range(1, 9)]
OLD = time.time() - 72 * 3600


def _write(path: Path, records: list[dict], *, old: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    if old:
        os.utime(path, (OLD, OLD))
    return path


def _user(text: str, **extra) -> dict:
    return {"type": "user", "uuid": "u", "timestamp": "2026-12-20T10:00:00Z", "message": {"role": "user", "content": text}, **extra}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(clean, "config", lambda: {
        "home": tmp_path, "archive": tmp_path / "archive", "keep_hours": 24.0,
        "roots": {"cc": [".claude/projects"], "cx": [".codex/sessions"], "agy": [".gemini/antigravity-cli"]},
    })
    cc = tmp_path / ".claude" / "projects" / "-work"
    cx = tmp_path / ".codex" / "sessions" / "2026" / "12" / "20"
    agy = tmp_path / ".gemini" / "antigravity-cli"
    s = {
        "cc_empty": _write(cc / f"{U[0]}.jsonl", [_user("<command-name>/login</command-name>"), {"type": "file-history-snapshot"}]),
        "cc_human": _write(cc / f"{U[1]}.jsonl", [_user("<command-name>/clear</command-name>"), _user("Please fix the exporter")]),
        "cc_sdk": _write(cc / f"{U[2]}.jsonl", [_user("Summarize the logs", promptSource="sdk")]),
        "cc_named": _write(cc / f"{U[3]}.jsonl", [{"type": "agent-name", "agentName": "ld-dev"}, _user("<teammate-message>hi</teammate-message>")]),
        "cc_recent": _write(cc / f"{U[4]}.jsonl", [_user("/exit")], old=False),
        "cx_human": _write(cx / "rollout-a.jsonl", [
            {"type": "session_meta", "payload": {"cwd": "/w"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n..."}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Rename the module"}]}},
        ]),
        "cx_subagent": _write(cx / "rollout-b.jsonl", [{"type": "session_meta", "payload": {"thread_source": "subagent"}}]),
        "cx_empty": _write(cx / "rollout-c.jsonl", [
            {"type": "session_meta", "payload": {"cwd": "/w"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>\n</environment_context>"}]}},
        ]),
        "agy_started": _write(agy / "brain" / U[5] / ".system_generated" / "logs" / "transcript.jsonl", [
            {"step_index": 0, "type": "SYSTEM_MESSAGE", "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=x sender={U[6]} priority=MESSAGE"}]),
        "agy_empty": _write(agy / "brain" / U[7] / ".system_generated" / "logs" / "transcript.jsonl", [
            {"step_index": 0, "type": "PLANNER_RESPONSE", "content": "hello"}]),
    }
    (cc / U[0] / "subagents").mkdir(parents=True)
    os.utime(_write(cc / U[0] / "subagents" / "agent-1.jsonl", [{"type": "assistant"}]), (OLD, OLD))
    os.utime(_write(agy / "conversations" / f"{U[7]}.db", []), (OLD, OLD))
    return tmp_path, s


@pytest.mark.parametrize("name, category", [
    ("cc_empty", "empty"), ("cc_human", "human"), ("cc_sdk", "empty"), ("cc_named", "protect"), ("cx_human", "human"),
    ("cx_subagent", "protect"), ("cx_empty", "empty"), ("agy_started", "protect"), ("agy_empty", "empty"),
])
def test_scan_categories(home, name, category):
    _, s = home
    harness = name.split("_")[0]
    assert clean.scan(harness, s[name])[0] == category


def test_default_is_a_dry_run_report(home, capsys):
    root, s = home
    clean.main([])
    out = capsys.readouterr().out
    listed = {line.split()[4] for line in out.splitlines() if line.startswith("would move")}
    assert listed == {str(s[k]) for k in ("cc_empty", "cc_sdk", "cx_empty", "agy_empty")}
    assert out.splitlines()[-1].endswith("(dry run; --run moves them)")
    assert all(p.exists() for p in s.values()) and not (root / "archive").exists()


def test_run_moves_sessions_with_their_folders_into_the_archive_layout(home, capsys):
    root, s = home
    clean.main(["--run"])
    archive = root / "archive"
    assert not s["cc_empty"].exists() and not s["cc_empty"].with_suffix("").exists()
    assert (archive / ".claude/projects/-work" / s["cc_empty"].name).is_file()
    assert (archive / ".claude/projects/-work" / U[0] / "subagents" / "agent-1.jsonl").is_file()
    assert (archive / ".codex/sessions/2026/12/20/rollout-c.jsonl").is_file()
    assert (archive / ".gemini/antigravity-cli/brain" / U[7] / ".system_generated/logs/transcript.jsonl").is_file()
    assert (archive / ".gemini/antigravity-cli/conversations" / f"{U[7]}.db").is_file()
    assert not (root / ".gemini/antigravity-cli/brain" / U[7]).exists()
    for kept in ("cc_human", "cc_named", "cc_recent", "cx_human", "cx_subagent", "agy_started"):
        assert s[kept].exists(), kept


def test_min_age_hours_and_identical_copy_already_archived(home, capsys):
    root, s = home
    clean.main(["--run", "--min-age-hours", "100"])
    assert all(p.exists() for p in s.values())  # .. nothing is 100 hours old
    dst = root / "archive" / ".codex/sessions/2026/12/20/rollout-c.jsonl"
    dst.parent.mkdir(parents=True)
    dst.write_bytes(s["cx_empty"].read_bytes())
    clean.main(["--run"])
    assert not s["cx_empty"].exists() and dst.is_file() and not dst.with_name("rollout-c.1.jsonl").exists()


def test_a_different_file_already_archived_is_kept_beside(home, capsys):
    root, s = home
    dst = root / "archive" / ".claude/projects/-work" / s["cc_sdk"].name
    dst.parent.mkdir(parents=True)
    dst.write_text("older copy\n")
    clean.main(["--run"])
    assert dst.read_text() == "older copy\n" and dst.with_name(f"{U[2]}.1.jsonl").is_file()


@pytest.mark.parametrize("text, human", [
    ("Fix it", True), ("/clear", False), ("<command-name>/x</command-name>", False), ("# AGENTS.md instructions\nbe nice", False),
    ("<USER_REQUEST>\nDo the thing\n</USER_REQUEST>", True), ("Context\n## My request for Codex:\nShip it", True), ("", False),
    ('<talker_agent_context>\n[2026-12-24T11:57:34-08:00] user: "Update the query"\n</talker_agent_context>', True),
    ('<USER_REQUEST>\n<voice_instructions>\nWith <talker_agent_context>\n</voice_instructions>\n<talker_agent_context>\n[2026-12-24T11:57:34-08:00] user: "Open admin"\n</talker_agent_context>\n</USER_REQUEST>', True),
    ('<talker_agent_context>\n[2026-12-24T11:57:32-08:00] talker: "Working."\n</talker_agent_context>', False),
    ('<talker_agent_context>\n</talker_agent_context>', False),
])
def test_typed(text, human):
    assert clean.typed(text) is human
