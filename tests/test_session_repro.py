from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

import gppu.sessions
from gppu.fs.handlers import SessionHandler
from gppu.sessions.registry import parse_session_file
from gppu.sessions.repro import (
    CATEGORIES,
    REPRO_RECORD_TYPE,
    REPRO_VERSION,
    _extract_uuids_from_cmdline,
    _extract_uuids_from_open_path,
    _is_harness_cli_process,
    backup_jsonl_file,
    canonicalize_folder,
    classify_message_deterministic,
    discover_active_session_ids,
    discover_jsonl_files,
    encode_claude_slug,
    extract_folder_signals,
    extract_jsonl_messages,
    extract_user_text,
    format_specs_markdown,
    is_session_file_active,
    normalize_category,
    query_jsonl_folder_report,
    query_jsonl_messages,
    read_jsonl_repro_meta,
    relocate_claude_session_file,
    reprocess_jsonl_file,
    reprocess_jsonl_records,
    reprocess_jsonl_roots,
    set_jsonl_folder_override,
)


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records),
        encoding="utf-8",
    )
    return path


def test_package_exports_and_categories() -> None:
    assert CATEGORIES == ("spec", "correction", "question", "decision", "steering")
    assert gppu.sessions.CATEGORIES == CATEGORIES
    assert normalize_category("spec") == "spec"
    assert normalize_category("question/thinking") == "question"
    assert normalize_category("thinking") == "question"
    assert normalize_category("DECISION") == "decision"
    assert normalize_category("steering") == "steering"
    with pytest.raises(ValueError):
        normalize_category("unknown_cat")


def test_deterministic_junk_passthrough_and_steering() -> None:
    # Removable junk
    for junk in (
        "/exit",
        "/clear",
        "/compact",
        "/model fable",
        "exit",
        "<command-name>/effort</command-name>",
        "<local-command-stdout>Set effort level to xhigh</local-command-stdout>",
        "reply ok",
        "A command failed. Diagnose the error",
        "[Request interrupted by user for tool use]",
        "///  /",
        "///",
        "",
    ):
        res = classify_message_deterministic(junk)
        assert res["action"] == "drop" and res["category"] == "junk", f"{junk!r} -> {res}"

    # isMeta local-command-caveat -> dropped, while skill / cross-session isMeta -> passthrough (preserved!)
    caveat = classify_message_deterministic(
        "<local-command-caveat>The command below was run directly</local-command-caveat>",
        raw_data={"isMeta": True},
    )
    assert caveat["action"] == "drop"

    skill_meta = classify_message_deterministic(
        "Base directory for this skill: C:\\Users\\Alex\\.claude\\skills\\foo",
        raw_data={"isMeta": True},
    )
    assert skill_meta["action"] == "passthrough"

    ipc_meta = classify_message_deterministic(
        'Another Claude session sent a message: <cross-session-message from="pipe">hi</cross-session-message>',
        raw_data={"isMeta": True},
    )
    assert ipc_meta["action"] == "passthrough"

    # Compaction summary and AGENTS.md preamble are passthrough (never deleted, never classified as Alex)
    assert classify_message_deterministic("This session is being continued from a previous conversation")["action"] == "passthrough"
    assert classify_message_deterministic("# AGENTS.md instructions for D:\\Dev")["action"] == "passthrough"
    assert classify_message_deterministic("hello", raw_data={"isSidechain": True})["action"] == "passthrough"
    assert classify_message_deterministic("", has_non_text_blocks=True)["action"] == "passthrough"

    # Bare steering continuations resolve deterministically to "steering"
    cont = classify_message_deterministic("continue")
    assert cont["action"] == "keep" and cont["resolved"] and cont["category"] == "steering"
    assert classify_message_deterministic("go ahead")["category"] == "steering"

    # Ambiguous short turns ("yes", "no", "approved") go to LLM so decision vs correction vs steering stays accurate
    for ambig in ("yes", "no", "approved", "Yes, continue"):
        res = classify_message_deterministic(ambig)
        assert res["action"] == "keep" and not res["resolved"], f"{ambig!r} -> {res}"

    # Envelopes unwrapped cleanly
    unwrapped = classify_message_deterministic(
        "<USER_REQUEST>\nWindows tools should be first. COmmits goesd w3ith sessions\n</USER_REQUEST>\n<ADDITIONAL_METADATA>now</ADDITIONAL_METADATA>"
    )
    assert unwrapped["action"] == "keep" and not unwrapped["resolved"]
    assert unwrapped["text"] == "Windows tools should be first. COmmits goesd w3ith sessions"

    ide = classify_message_deterministic("<ide_opened_file>Opened foo.py</ide_opened_file>\n\nBuild session-repro")
    assert ide["action"] == "keep" and not ide["resolved"] and ide["text"] == "Build session-repro"


def test_extract_user_text_across_harnesses() -> None:
    assert extract_user_text({"message": {"content": "hello cc"}}, harness="cc") == "hello cc"
    assert extract_user_text({"attachment": {"type": "queued_command", "prompt": "queued!"}}, harness="cc") == "queued!"
    assert extract_user_text({"payload": {"content": [{"type": "input_text", "text": "hello cx"}]}}, harness="cx") == "hello cx"
    assert extract_user_text({"type": "USER_INPUT", "content": "<USER_REQUEST>\nhi agy\n</USER_REQUEST>"}, harness="agy").startswith("<USER_REQUEST>")
    assert extract_user_text({"role": "user", "content": "hello hermes"}, harness="hermes") == "hello hermes"


def test_canonicalize_folder_and_slug_encoding() -> None:
    known = ("RAN", "RAN/AI", "RAN/Hosts", "RAN/Services/OpenViking", "CRAP", "IoT", "gppu", "y2")
    for raw in (r"D:\Dev\RAN", "d:/Dev/RAN", "D--Dev-RAN", "d--Dev-RAN", "-home-alex-RAN", "-Users-alex-RAN", "/mnt/d/Dev/RAN", "/Users/alex/RAN"):
        res = canonicalize_folder(raw, dev_root=None, known_repos=known)
        assert res["canonical_folder"] == "RAN", f"{raw} -> {res}"
        assert res["is_catchall"] is False

    for raw in (r"D:\SD.agents", "/mnt/d/SD.agents", "/mnt/S1/SD.agents", "/Users/alex/SD.agents"):
        assert canonicalize_folder(raw, dev_root=None, known_repos=known)["canonical_folder"] == "SD.agents"

    assert canonicalize_folder("-home-alex-RAN-IoT", dev_root=None, known_repos=known)["canonical_folder"] == "IoT"
    assert canonicalize_folder("-home-alex-RAN-appdaemon--adev-Y2", dev_root=None, known_repos=known)["canonical_folder"] == "y2"
    assert canonicalize_folder("-home-alex-AGENTS-md", dev_root=None, known_repos=known)["canonical_folder"] == "AGENTS.md"

    for catchall in (r"D:\Dev", "D--Dev", "-home-alex", "-Users-alex", "C--Users-Alex--", r"D:\Work", r"D:\_", "D---", ""):
        res = canonicalize_folder(catchall, dev_root=None, known_repos=known)
        assert res["is_catchall"] is True, f"expected catchall for {catchall}: {res}"

    assert encode_claude_slug(r"D:\Dev\gppu") == "D--Dev-gppu"
    assert encode_claude_slug(r"C:\.cache\gsck") == "C---cache-gsck"
    assert encode_claude_slug("/home/alex/RAN") == "-home-alex-RAN"


def test_reprocess_claude_code_jsonl_removes_junk_relinks_uuids_and_preserves_tool_results(tmp_path: Path) -> None:
    uid = "11111111-1111-4111-8111-111111111111"
    known = ("RAN", "RAN/Hosts", "CRAP", "CRAP/Projects/Dagster26", "IoT", "gppu")
    records = [
        {"type": "custom-title", "customTitle": "Dagster26 backfill", "sessionId": uid},
        {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": uid, "cwd": r"D:\Dev", "isMeta": True, "timestamp": "2026-12-08T10:00:00Z", "message": {"role": "user", "content": "<local-command-caveat>cmd</local-command-caveat>"}},
        {"type": "user", "uuid": "u2", "parentUuid": "u1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:01Z", "message": {"role": "user", "content": "<command-name>/model</command-name>"}},
        {"type": "user", "uuid": "u3", "parentUuid": "u2", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:05Z", "message": {"role": "user", "content": "Add bakfill suport for llm log arhives"}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u3", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:10Z", "message": {"role": "assistant", "model": "claude-opus-4-6", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": r"D:\Dev\CRAP\Projects\Dagster26\sessions\importer.py"}}]}},
        {"type": "user", "uuid": "tr1", "parentUuid": "a1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:11Z", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
        {"type": "user", "uuid": "u4", "parentUuid": "tr1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:20Z", "message": {"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "abc"}}, {"type": "text", "text": "No, do not delet files, archive them"}]}},
        {"type": "user", "uuid": "u5", "parentUuid": "u4", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:30Z", "message": {"role": "user", "content": "Put these under gppu.sessions"}},
        {"type": "user", "uuid": "u6", "parentUuid": "u5", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:35Z", "message": {"role": "user", "content": "Good coverage?"}},
        {"type": "user", "uuid": "u7", "parentUuid": "u6", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:40Z", "message": {"role": "user", "content": "continue"}},
        {"type": "user", "uuid": "u8", "parentUuid": "u7", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:45Z", "message": {"role": "user", "content": "/exit"}},
        {"type": "last-prompt", "leafUuid": "u8", "sessionId": uid},
    ]

    def fake_llm(ctx, numbered, folders, *, model="haiku"):
        # Junk (u1, u2, u8), tool_result (tr1), and bare steering (u7) must NOT be sent to LLM!
        assert [idx for idx, _ in numbered] == [3, 4, 5, 6]
        assert ctx["is_catchall"] is True
        # Tool call path signal detected Dagster26 even though user message u3 didn't mention Dagster26!
        assert any(f == "CRAP/Projects/Dagster26" for f, _ in ctx["path_signals"])
        return {
            "messages": [
                {"idx": 3, "category": "spec", "clean_text": "Add backfill support for LLM log archives."},
                {"idx": 4, "category": "correction", "clean_text": "No, do not delete files; archive them."},
                {"idx": 5, "category": "decision", "clean_text": "Put these under gppu.sessions."},
                {"idx": 6, "category": "question", "clean_text": "Good coverage?"},
            ],
            "folder": {
                "resolved_folder": "CRAP/Projects/Dagster26",
                "status": "relocated",
                "reason": "Tool call edited Dagster26 importer.",
                "confidence": "high",
            },
        }

    src = _write_jsonl(tmp_path / "projects" / "D--Dev" / f"{uid}.jsonl", records)
    old_mtime = datetime(2026, 12, 8, 10, 1, tzinfo=UTC).timestamp()
    os.utime(src, (old_mtime, old_mtime))
    orig_bytes = src.read_bytes()
    backup_dir = tmp_path / "repro-backups"

    res = reprocess_jsonl_file(src, backup_dir=backup_dir, known_folders=known, dev_root=None, llm_fn=fake_llm)
    assert res["status"] == "ok"
    assert res["removed_junk"] == 3
    assert res["counts"] == {"spec": 1, "correction": 1, "decision": 1, "question": 1, "steering": 1}
    assert res["session_repro"]["resolved_folder"] == "CRAP/Projects/Dagster26"
    assert res["session_repro"]["folder_status"] == "relocated"

    # Original mtime preserved and untouched backup created
    assert abs(src.stat().st_mtime - old_mtime) < 1e-3
    bak = Path(res["backup_path"])
    assert bak.is_file() and bak.read_bytes() == orig_bytes

    # Verify rewritten JSONL content directly (greppability + UUID chain + image block + tool_result)
    raw_text_on_disk = src.read_text(encoding="utf-8")
    assert '"category":"spec"' in raw_text_on_disk
    assert "Add backfill support for LLM log archives." in raw_text_on_disk
    assert "bakfill" not in raw_text_on_disk
    assert "/exit" not in raw_text_on_disk
    assert "<command-name>" not in raw_text_on_disk

    written = [json.loads(line) for line in raw_text_on_disk.splitlines()]
    by_uuid = {r["uuid"]: r for r in written if "uuid" in r}
    assert set(by_uuid.keys()) == {"u3", "a1", "tr1", "u4", "u5", "u6", "u7"}
    assert by_uuid["u3"]["parentUuid"] is None  # u1 & u2 removed -> relinked past both to None
    assert by_uuid["tr1"]["message"]["content"][0]["type"] == "tool_result"
    assert "repro" not in by_uuid["tr1"]
    # Image block preserved alongside cleaned text block!
    assert by_uuid["u4"]["message"]["content"][0]["type"] == "image"
    assert by_uuid["u4"]["message"]["content"][1]["text"] == "No, do not delete files; archive them."
    assert by_uuid["u4"]["repro"]["category"] == "correction"
    # last-prompt leafUuid relinked past removed u8 -> u7
    last_prompt = next(r for r in written if r.get("type") == "last-prompt")
    assert last_prompt["leafUuid"] == "u7"
    assert written[-1]["type"] == REPRO_RECORD_TYPE

    # SessionHandler & parse_session_file still parse rewritten JSONL cleanly without span pollution!
    parsed_h = SessionHandler.parse(src)
    assert parsed_h.type == "cc"
    assert parsed_h.uid == uid
    assert parsed_h.span is not None
    assert parsed_h.span.end.astimezone(UTC) == datetime(2026, 12, 8, 10, 0, 40, tzinfo=UTC)

    parsed_r = parse_session_file(src, keep_messages=True, strict=True)
    assert parsed_r.uid == uid
    assert "Add backfill support for LLM log archives." in parsed_r.human_messages

    # Idempotency: second run skips without calling LLM
    called = False

    def fail_if_called(*_a, **_kw):
        nonlocal called
        called = True
        raise AssertionError("LLM should not be called on already-reprocessed file")

    res2 = reprocess_jsonl_file(src, backup_dir=backup_dir, known_folders=known, dev_root=None, llm_fn=fail_if_called)
    assert res2["status"] == "skipped_already_reprocessed"
    assert not called

    # Resumed session: appending a new turn after session-repro triggers automatic reprocess & preserves original backup!
    with src.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "user", "uuid": "u9", "parentUuid": "u7", "sessionId": uid, "cwd": r"D:\Dev",
            "timestamp": "2026-12-08T10:05:00Z", "message": {"role": "user", "content": "Ship it"}
        }) + "\n")
    res3 = reprocess_jsonl_file(src, backup_dir=backup_dir, known_folders=known, dev_root=None, deterministic_only=True)
    assert res3["status"] == "ok"
    assert res3["backup_path"] == str(bak)
    assert bak.read_bytes() == orig_bytes  # untouched original still preserved!
    reloaded = [json.loads(l) for l in src.read_text(encoding="utf-8").splitlines()]
    assert sum(1 for r in reloaded if r.get("type") == REPRO_RECORD_TYPE) == 1
    assert reloaded[-1]["type"] == REPRO_RECORD_TYPE
    by_uuid_after = {r["uuid"]: r for r in reloaded if "uuid" in r}
    # Prior LLM categories, changed flags, and relocated folder survive incremental resume!
    assert by_uuid_after["u3"]["repro"] == {"v": REPRO_VERSION, "category": "spec", "changed": True}
    assert by_uuid_after["u4"]["repro"]["category"] == "correction"
    assert by_uuid_after["u5"]["repro"]["category"] == "decision"
    assert by_uuid_after["u6"]["repro"]["category"] == "question"
    assert by_uuid_after["u9"]["repro"]["category"] == "steering"
    assert reloaded[-1]["repro"]["resolved_folder"] == "CRAP/Projects/Dagster26"
    assert reloaded[-1]["repro"]["folder_status"] == "relocated"


def test_reprocess_codex_paginated_jsonl_dedupes_event_and_response_pairs(tmp_path: Path) -> None:
    uid = "22222222-2222-4222-8222-222222222222"
    records = [
        {"ordinal": 0, "timestamp": "2026-12-08T11:00:00Z", "type": "session_meta", "payload": {"id": uid, "cwd": "/Users/alex/RAN", "history_mode": "paginated"}},
        {"ordinal": 1, "timestamp": "2026-12-08T11:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions for /Users/alex/RAN"}]}},
        {"ordinal": 2, "timestamp": "2026-12-08T11:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "/clear"}},
        {"ordinal": 3, "timestamp": "2026-12-08T11:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "/clear"}]}},
        {"ordinal": 4, "timestamp": "2026-12-08T11:00:05Z", "type": "event_msg", "payload": {"type": "user_message", "message": "I like to repor jsonl directly"}},
        {"ordinal": 5, "timestamp": "2026-12-08T11:00:05Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "I like to repor jsonl directly"}]}},
        {"ordinal": 6, "timestamp": "2026-12-08T11:00:09Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done"}]}},
    ]

    def fake_llm(ctx, numbered, folders, *, model="haiku"):
        # Only ONE numbered message (paired event_msg + response_item collapsed; AGENTS.md passthrough; /clear dropped)
        assert numbered == [(3, "I like to repor jsonl directly")]
        return {
            "messages": [{"idx": 3, "category": "spec", "clean_text": "I like to repro jsonl directly."}],
            "folder": {"resolved_folder": "RAN", "status": "ok", "reason": "", "confidence": "high"},
        }

    p = _write_jsonl(tmp_path / f"rollout-2026-12-08-{uid}.jsonl", records)
    res = reprocess_jsonl_file(p, known_folders=("RAN",), dev_root=None, llm_fn=fake_llm)
    assert res["status"] == "ok"
    assert res["removed_junk"] == 1
    assert res["counts"] == {"spec": 1}
    assert res["session_repro"]["canonical_folder"] == "RAN"
    assert res["session_repro"]["folder_status"] == "normalized"

    written = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]
    # Sequential ordinals preserved after removing 2 lines (/clear pair) and appending session-repro
    assert [r["ordinal"] for r in written] == list(range(len(written)))
    # AGENTS.md preamble untouched
    assert any("AGENTS.md instructions" in json.dumps(r) for r in written)
    # Both event_msg and response_item have cleaned text, but ONLY response_item has repro tag -> zero duplicate grep hits!
    raw = p.read_text(encoding="utf-8")
    assert "repor" not in raw
    assert raw.count('"category":"spec"') == 1

    extracted = extract_jsonl_messages(p, categories=("spec",))
    assert len(extracted) == 1
    assert extracted[0]["clean_text"] == "I like to repro jsonl directly."


def test_reprocess_agy_gemini_subagent_and_junk_only_guards(tmp_path: Path) -> None:
    # 1. Antigravity
    agy_uid = "33333333-3333-4333-8333-333333333333"
    agy_records = [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T12:00:00Z", "content": "<USER_REQUEST>\nKeep menue clean\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-08T12:00:05Z", "content": "Sure"},
    ]
    agy_out = reprocess_jsonl_records(
        agy_records,
        path=tmp_path / "brain" / agy_uid / ".system_generated" / "logs" / "transcript.jsonl",
        known_folders=("RAN",),
        dev_root=None,
        llm_fn=lambda ctx, num, f, **kw: {
            "messages": [{"idx": 1, "category": "spec", "clean_text": "Keep menu clean."}],
            "folder": {"resolved_folder": "RAN", "status": "relocated", "reason": "menu", "confidence": "high"},
        },
    )
    assert agy_out["skipped_reason"] is None
    assert agy_out["records"][0]["content"] == "Keep menu clean."
    assert agy_out["records"][0]["repro"]["category"] == "spec"

    # 2. Gemini CLI
    gem_records = [
        {"sessionId": "gem-1", "projectHash": "abc", "startTime": "2026-12-08T12:00:00Z"},
        {"$set": {"messages": [
            {"type": "user", "content": "/exit", "timestamp": "2026-12-08T12:00:01Z"},
            {"type": "user", "content": "continue", "timestamp": "2026-12-08T12:00:02Z"},
            {"type": "gemini", "content": "ok", "timestamp": "2026-12-08T12:00:03Z"},
        ]}},
    ]
    gem_out = reprocess_jsonl_records(gem_records, dev_root=None, deterministic_only=True)
    assert gem_out["skipped_reason"] is None
    assert gem_out["removed_junk"] == 1
    assert len(gem_out["records"][1]["$set"]["messages"]) == 2
    assert gem_out["records"][1]["$set"]["messages"][0]["repro"]["category"] == "steering"

    # 3. Subagent transcript skipped cleanly
    sub_records = [
        {"type": "user", "agentId": "sub1", "sessionId": agy_uid, "isSidechain": True, "message": {"role": "user", "content": "subagent prompt"}},
    ]
    sub_out = reprocess_jsonl_records(sub_records, dev_root=None, deterministic_only=True)
    assert sub_out["skipped_reason"] == "subagent_session"

    # 4. Junk-only 1-line transcript skipped cleanly rather than writing an unparseable husk
    junk_only = [
        {"type": "user", "sessionId": agy_uid, "uuid": "u1", "message": {"role": "user", "content": "/exit"}},
    ]
    junk_out = reprocess_jsonl_records(junk_only, dev_root=None, deterministic_only=True)
    assert junk_out["skipped_reason"] == "junk_only_session"

    # 5. Hallucinated LLM folder not in known_folders is rejected (keeps canonical_folder)
    halluc_records = [
        {"type": "user", "sessionId": agy_uid, "uuid": "u1", "cwd": r"D:\_", "message": {"role": "user", "content": "Add fields to OntologyEntity fileclass"}},
        {"type": "assistant", "sessionId": agy_uid, "uuid": "a1", "parentUuid": "u1", "message": {"role": "assistant", "content": "Done"}},
    ]
    halluc_out = reprocess_jsonl_records(
        halluc_records,
        known_folders=("RAN", "gppu"),
        dev_root=None,
        llm_fn=lambda ctx, num, f, **kw: {
            "messages": [{"idx": 1, "category": "spec", "clean_text": "Add fields to OntologyEntity fileclass."}],
            "folder": {"resolved_folder": "fileclass", "status": "relocated", "reason": "invented", "confidence": "high"},
        },
    )
    assert halluc_out["session_repro"]["resolved_folder"] == "D:/_"
    assert halluc_out["session_repro"]["folder_status"] == "ok"


def test_roots_query_override_markdown_and_relocate_claude_file(tmp_path: Path) -> None:
    # Build fake local dev root with RAN/Hosts
    dev_root = tmp_path / "Dev"
    (dev_root / "RAN" / "Hosts").mkdir(parents=True)
    projects_root = tmp_path / ".claude" / "projects"

    uid = "44444444-4444-4444-8444-444444444444"
    src = _write_jsonl(
        projects_root / "D--Dev" / f"{uid}.jsonl",
        [
            {"type": "custom-title", "customTitle": "TUI layout", "sessionId": uid},
            {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T09:00:00Z", "message": {"role": "user", "content": "Windows tools should be first in RAN/Hosts"}},
            {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T09:00:05Z", "message": {"role": "assistant", "content": "ok"}},
        ],
    )
    # Companion directory to confirm relocation moves it too
    comp_file = projects_root / "D--Dev" / uid / "tool-results" / "out.txt"
    comp_file.parent.mkdir(parents=True)
    comp_file.write_text("tool output", encoding="utf-8")

    # Ignored subagent file inside companion/subagents must NOT be scanned by discover_jsonl_files
    _write_jsonl(
        projects_root / "D--Dev" / uid / "subagents" / "agent-abc.jsonl",
        [{"type": "user", "agentId": "abc", "sessionId": uid, "isSidechain": True, "message": {"role": "user", "content": "internal"}}],
    )
    discovered = discover_jsonl_files([projects_root], min_age_minutes=0.0)
    assert discovered == [src]

    def fake_llm(ctx, numbered, folders, *, model="haiku"):
        return {
            "messages": [{"idx": 1, "category": "spec", "clean_text": "Windows tools should be first in RAN/Hosts."}],
            "folder": {"resolved_folder": "RAN/Hosts", "status": "relocated", "reason": "Mentions RAN/Hosts", "confidence": "high"},
        }

    # Dry run leaves file untouched
    dry = reprocess_jsonl_roots([projects_root], since="all", min_age_minutes=0.0, dev_root=dev_root, dry_run=True, llm_fn=fake_llm)
    assert dry["files_processed"] == 1
    assert read_jsonl_repro_meta(src) is None

    # Real run + query specs + query folders + markdown
    run = reprocess_jsonl_roots([projects_root], since="all", min_age_minutes=0.0, backup_dir=tmp_path / "bak", dev_root=dev_root, dry_run=False, llm_fn=fake_llm)
    assert run["files_processed"] == 1
    assert run["folders_relocated"] == 1

    specs = query_jsonl_messages([projects_root], categories=("spec",), folder="RAN")
    assert len(specs) == 1
    assert specs[0]["clean_text"] == "Windows tools should be first in RAN/Hosts."
    assert specs[0]["resolved_folder"] == "RAN/Hosts"

    md = format_specs_markdown(specs)
    assert "## RAN/Hosts" in md
    assert "- Windows tools should be first in RAN/Hosts." in md

    frep = query_jsonl_folder_report([projects_root], relocated_only=True)
    assert len(frep["sessions"]) == 1 and frep["folders"][0]["folder"] == "RAN/Hosts"

    # Manual folder override directly in JSONL
    ov = set_jsonl_folder_override(src, "RAN")
    assert ov["resolved_folder"] == "RAN" and ov["folder_status"] == "override"
    assert read_jsonl_repro_meta(src)["resolved_folder"] == "RAN"

    # Physical Claude Code relocation into target project slug folder
    moved = relocate_claude_session_file(src, "RAN/Hosts", dev_root=dev_root, dry_run=False)
    assert moved["status"] == "moved"
    dst = Path(moved["dst"])
    assert dst.is_file() and not src.exists()
    assert dst.parent.name == encode_claude_slug(dev_root / "RAN" / "Hosts")
    assert (dst.parent / uid / "tool-results" / "out.txt").is_file()
    moved_lines = [json.loads(l) for l in dst.read_text(encoding="utf-8").splitlines()]
    assert moved_lines[1]["cwd"] == str(dev_root / "RAN" / "Hosts")
    # Relocated file still carries original pre-repro provenance hash so untouched raw mirror stays superseded
    from gppu.sessions.registry import compare_transcript_copies

    orig_raw = [
        {"type": "custom-title", "customTitle": "TUI layout", "sessionId": uid},
        {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T09:00:00Z", "message": {"role": "user", "content": "Windows tools should be first in RAN/Hosts"}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T09:00:05Z", "message": {"role": "assistant", "content": "ok"}},
    ]
    reloc_cmp = compare_transcript_copies([
        {"source": "sd/raw.jsonl", "uid": uid, "harness": "cc", "records": orig_raw},
        {"source": "local/moved.jsonl", "uid": uid, "harness": "cc", "records": moved_lines},
    ])
    assert reloc_cmp["status"] == "ready"
    assert reloc_cmp["canonical_source"] == "local/moved.jsonl"

    signals = extract_folder_signals(["Look at D:/Dev/IoT and Dagster26"], ("IoT", "CRAP/Projects/Dagster26"))
    assert any(f == "IoT" for f, _ in signals)
    assert any(f == "CRAP/Projects/Dagster26" for f, _ in signals)


def test_long_message_lossless_and_llm_truncation_guard() -> None:
    uid = "66666666-6666-4666-8666-666666666666"
    long_body = "Spec header:\n" + ("Requirement line with details about linked data and gppu.\n" * 120)
    assert len(long_body) > 4000
    med_body = "Detailed specification paragraph: " + ("must preserve all user content verbatim without summarizing it. " * 6)
    assert 200 <= len(med_body) <= 4000

    records = [
        {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": uid, "cwd": r"D:\Dev\gppu", "message": {"role": "user", "content": long_body}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": uid, "cwd": r"D:\Dev\gppu", "message": {"role": "assistant", "content": "Should we use LinkML or raw SQL?"}},
        {"type": "user", "uuid": "u2", "parentUuid": "a1", "sessionId": uid, "cwd": r"D:\Dev\gppu", "message": {"role": "user", "content": med_body}},
        {"type": "assistant", "uuid": "a2", "parentUuid": "u2", "sessionId": uid, "cwd": r"D:\Dev\gppu", "message": {"role": "assistant", "content": "Confirm LinkML?"}},
        {"type": "user", "uuid": "u3", "parentUuid": "a2", "sessionId": uid, "cwd": r"D:\Dev\gppu", "message": {"role": "user", "content": "yes"}},
    ]

    seen_reply_ctx: dict[int, str] = {}

    def hostile_llm(ctx, numbered, folders, *, model="haiku"):
        seen_reply_ctx.update(ctx.get("reply_context") or {})
        return {
            "messages": [
                {"idx": 1, "category": "spec", "clean_text": "TRUNCATED SHORT VERSION"},
                {"idx": 2, "category": "spec", "clean_text": "Too short summary."},
                {"idx": 3, "category": "decision", "clean_text": "Yes."},
            ],
            "folder": {"resolved_folder": "gppu", "status": "ok", "reason": "", "confidence": "high"},
        }

    out = reprocess_jsonl_records(records, known_folders=("gppu",), dev_root=None, llm_fn=hostile_llm)
    assert out["records"][0]["message"]["content"] == long_body.strip()
    assert out["records"][0]["repro"] == {"v": REPRO_VERSION, "category": "spec", "changed": False}
    # Destructive summarization on >=200-char message rejected while keeping category
    assert out["records"][2]["message"]["content"] == med_body.strip()
    assert out["records"][2]["repro"] == {"v": REPRO_VERSION, "category": "spec", "changed": False}
    # Short reply received preceding assistant context and cleaned cleanly
    assert "Confirm LinkML?" in seen_reply_ctx.get(3, "")
    assert out["records"][4]["repro"]["category"] == "decision"
    assert out["records"][4]["message"]["content"] == "Yes."


def test_deterministic_only_does_not_fake_steering_and_preserves_overrides(tmp_path: Path) -> None:
    uid = "77777777-7777-4777-8777-777777777777"
    p = _write_jsonl(
        tmp_path / f"{uid}.jsonl",
        [
            {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:00Z", "message": {"role": "user", "content": "/exit"}},
            {"type": "user", "uuid": "u2", "parentUuid": "u1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:05Z", "message": {"role": "user", "content": "Build feature X with strict schema"}},
            {"type": "assistant", "uuid": "a1", "parentUuid": "u2", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:08Z", "message": {"role": "assistant", "content": "ok"}},
            {"type": "user", "uuid": "u3", "parentUuid": "a1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:10Z", "message": {"role": "user", "content": "continue"}},
        ],
    )

    # 1. Manual override on unreprocessed file must NOT cause deterministic_only to skip reprocessing!
    set_jsonl_folder_override(p, "RAN/Hosts")
    res_det = reprocess_jsonl_file(p, known_folders=("RAN", "RAN/Hosts", "gppu"), dev_root=None, deterministic_only=True)
    assert res_det["status"] == "ok"
    assert res_det["removed_junk"] == 1
    assert res_det["counts"] == {"steering": 1}
    assert res_det["session_repro"]["unclassified"] == 1
    assert res_det["session_repro"]["resolved_folder"] == "RAN/Hosts"
    assert res_det["session_repro"]["folder_status"] == "override"
    # u2 must remain untagged (NOT falsely tagged "steering"!)
    written = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]
    u2 = next(r for r in written if r.get("uuid") == "u2")
    u3 = next(r for r in written if r.get("uuid") == "u3")
    assert "repro" not in u2
    assert u3["repro"]["category"] == "steering"

    # 2. Subsequent full LLM pass classifies ONLY the unresolved u2, and preserves manual folder override!
    llm_seen: list[int] = []

    def fake_llm(ctx, numbered, folders, *, model="haiku"):
        llm_seen.extend(i for i, _ in numbered)
        return {
            "messages": [{"idx": numbered[0][0], "category": "spec", "clean_text": "Build feature X with strict schema."}],
            "folder": {"resolved_folder": "gppu", "status": "relocated", "reason": "guess", "confidence": "high"},
        }

    res_full = reprocess_jsonl_file(p, known_folders=("RAN", "RAN/Hosts", "gppu"), dev_root=None, llm_fn=fake_llm)
    assert res_full["status"] == "ok"
    assert llm_seen == [1]
    assert res_full["counts"] == {"spec": 1, "steering": 1}
    assert res_full["session_repro"]["resolved_folder"] == "RAN/Hosts"
    assert res_full["session_repro"]["folder_status"] == "override"


def test_models_not_polluted_and_tail_scan_past_64kib_and_queued_origins(tmp_path: Path) -> None:
    uid = "88888888-8888-4888-8888-888888888888"
    # 1. SessionHandler.models() must NOT pick up repro_model="haiku"
    agy_recs = [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T12:00:00Z", "content": "Keep UI fast"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-08T12:00:05Z", "model": "gemini-4-neon-high", "content": "ok"},
    ]
    agy_out = reprocess_jsonl_records(
        agy_recs,
        known_folders=("RAN",),
        dev_root=None,
        llm_fn=lambda ctx, num, f, **kw: {
            "messages": [{"idx": 1, "category": "spec", "clean_text": "Keep UI fast."}],
            "folder": {"resolved_folder": "RAN", "status": "ok", "reason": "", "confidence": "high"},
        },
    )
    assert SessionHandler.models(tuple(agy_out["records"])) == ("gemini-4-neon-high",)
    assert agy_out["session_repro"]["repro_model"] == "haiku"
    assert "model" not in agy_out["session_repro"]

    # 2. Non-human queued_command (peer / task-notification / None) ignored; human queued_command kept!
    cc_recs = [
        {"type": "attachment", "uuid": "q1", "sessionId": uid, "cwd": r"D:\Dev\RAN", "attachment": {"type": "queued_command", "origin": {"kind": "peer"}, "prompt": "Peer plain text message"}},
        {"type": "attachment", "uuid": "q2", "sessionId": uid, "cwd": r"D:\Dev\RAN", "attachment": {"type": "queued_command", "origin": {"kind": "task-notification"}, "prompt": "Task done"}},
        {"type": "attachment", "uuid": "q3", "sessionId": uid, "cwd": r"D:\Dev\RAN", "attachment": {"type": "queued_command", "origin": {"kind": "human"}, "prompt": "Epochs are named periods"}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "q3", "sessionId": uid, "cwd": r"D:\Dev\RAN", "message": {"role": "assistant", "content": "Noted"}},
    ]
    p = _write_jsonl(tmp_path / f"{uid}.jsonl", cc_recs)
    seen_q: list[str] = []

    def fake_llm(ctx, numbered, folders, *, model="haiku"):
        seen_q.extend(t for _, t in numbered)
        return {
            "messages": [{"idx": numbered[0][0], "category": "spec", "clean_text": "Epochs are named periods."}],
            "folder": {"resolved_folder": "RAN", "status": "ok", "reason": "", "confidence": "high"},
        }

    res = reprocess_jsonl_file(p, known_folders=("RAN",), dev_root=None, llm_fn=fake_llm)
    assert seen_q == ["Epochs are named periods"]
    assert res["counts"] == {"spec": 1}

    # 3. Appending >64 KiB after session-repro: read_jsonl_repro_meta & extract_jsonl_messages STILL find it!
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "assistant", "uuid": "a2", "parentUuid": "a1", "sessionId": uid, "cwd": r"D:\Dev\RAN",
            "timestamp": "2026-12-08T12:15:00Z", "message": {"role": "assistant", "content": "B" * 80000},
        }) + "\n")
    meta_after = read_jsonl_repro_meta(p)
    assert meta_after is not None and meta_after["uid"] == uid
    extracted = extract_jsonl_messages(p, categories=("spec",))
    assert len(extracted) == 1 and extracted[0]["clean_text"] == "Epochs are named periods."


def test_slug_underscores_dotdirs_agy_dedup_summaries_and_resumed_paginated_codex(tmp_path: Path) -> None:
    import sqlite3

    # 1. Underscore and dot-prefixed directory decoding on real dev_root
    dev = tmp_path / "Dev"
    (dev / "RAN" / "Systems" / "static_sites").mkdir(parents=True)
    (dev / "CRAP" / "Projects" / "file_indexer").mkdir(parents=True)
    (dev / "RAN" / ".claude" / "worktrees").mkdir(parents=True)
    assert canonicalize_folder("D--Dev-RAN-Systems-static-sites", dev_root=dev)["canonical_folder"] == "RAN/Systems/static_sites"
    assert canonicalize_folder("D--Dev-CRAP-Projects-file-indexer", dev_root=dev)["canonical_folder"] == "CRAP/Projects/file_indexer"
    assert canonicalize_folder("D--Dev-RAN--claude-worktrees", dev_root=dev)["canonical_folder"] == "RAN/.claude/worktrees"

    # 2. Antigravity deduplicates transcript_full.jsonl, reads cwd/title from conversation_summaries.db, skips subagents
    agy_root = tmp_path / "antigravity"
    main_uid = "99999999-9999-4999-8999-999999999999"
    sub_uid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    main_logs = agy_root / "brain" / main_uid / ".system_generated" / "logs"
    sub_logs = agy_root / "brain" / sub_uid / ".system_generated" / "logs"
    t_main = _write_jsonl(main_logs / "transcript.jsonl", [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T12:00:00Z", "content": "continue"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-08T12:00:05Z", "content": "ok"},
    ])
    _write_jsonl(main_logs / "transcript_full.jsonl", [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T12:00:00Z", "content": "continue"},
    ])
    t_sub = _write_jsonl(sub_logs / "transcript.jsonl", [
        {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": "2026-12-08T12:00:00Z", "content": "<subagent_reminder>sub</subagent_reminder>"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-08T12:00:05Z", "content": "done"},
    ])
    con = sqlite3.connect(agy_root / "conversation_summaries.db")
    con.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INT, "
        "workspace_uris TEXT, parent_conversation_id TEXT, nesting_depth INT, last_modified_time TEXT)"
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, '', 2, ?, '', 0, '2026-12-08T12:00:05Z')",
        (main_uid, "AGY Main Task", json.dumps(["file:///D:/Dev/RAN/Hosts"])),
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, '', 2, ?, ?, 1, '2026-12-08T12:00:05Z')",
        (sub_uid, "AGY Sub", json.dumps(["file:///D:/Dev/RAN/Hosts"]), main_uid),
    )
    con.commit()
    con.close()

    discovered = discover_jsonl_files([agy_root], min_age_minutes=0.0)
    assert t_main in discovered
    assert (main_logs / "transcript_full.jsonl") not in discovered
    assert discover_jsonl_files([agy_root], limit=0) == []

    res_main = reprocess_jsonl_file(t_main, dev_root=dev, deterministic_only=True)
    assert res_main["status"] == "ok"
    assert res_main["session_repro"]["canonical_folder"] == "RAN/Hosts"
    assert res_main["session_repro"]["title"] == "AGY Main Task"

    res_sub = reprocess_jsonl_file(t_sub, dev_root=dev, deterministic_only=True)
    assert res_sub["status"] == "skipped_subagent_session"

    # 3. Reverse-ordered Codex (response_item before event_msg) + resumed paginated Codex with duplicate ordinal
    cx_uid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    cx_file = _write_jsonl(
        tmp_path / f"rollout-2026-12-08-{cx_uid}.jsonl",
        [
            {"ordinal": 0, "timestamp": "2026-12-08T11:00:00Z", "type": "session_meta", "payload": {"id": cx_uid, "cwd": "/home/alex/RAN", "history_mode": "paginated"}},
            {"ordinal": 1, "timestamp": "2026-12-08T11:00:05Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue"}]}},
            {"ordinal": 2, "timestamp": "2026-12-08T11:00:05Z", "type": "event_msg", "payload": {"type": "user_message", "message": "continue"}},
            {"ordinal": 3, "timestamp": "2026-12-08T11:00:09Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done"}]}},
        ],
    )
    r_cx = reprocess_jsonl_file(cx_file, dev_root=None, deterministic_only=True)
    assert r_cx["status"] == "ok"
    assert r_cx["counts"] == {"steering": 1}  # paired cleanly, NOT counted twice!
    assert cx_file.read_text(encoding="utf-8").count('"category":"steering"') == 1

    # Simulate Codex v0.174 resume duplicating the ordinal of session-repro (ordinal 4)
    with cx_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ordinal": 4, "timestamp": "2026-12-08T11:10:00Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Resumed"}]}}) + "\n")
    set_jsonl_folder_override(cx_file, "RAN/Hosts")
    reloaded_cx = [json.loads(l) for l in cx_file.read_text(encoding="utf-8").splitlines()]
    assert [r["ordinal"] for r in reloaded_cx] == list(range(len(reloaded_cx)))
    assert reloaded_cx[-1]["repro"]["resolved_folder"] == "RAN/Hosts"


def test_multichunk_picks_best_folder_and_llm_junk_with_image_passthrough() -> None:
    uid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    records = [
        {"type": "user", "uuid": f"u{i}", "parentUuid": None if i == 0 else f"u{i-1}", "sessionId": uid, "cwd": r"D:\Dev", "message": {"role": "user", "content": f"Substantive turn number {i} " + ("detail " * 80)}}
        for i in range(1, 29)
    ]
    records.append({
        "type": "user", "uuid": "u_img", "parentUuid": "u28", "sessionId": uid, "cwd": r"D:\Dev",
        "message": {"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "xyz"}}, {"type": "text", "text": "weird automated echo"}]},
    })

    calls = 0

    def multi_llm(ctx, numbered, folders, *, model="haiku"):
        nonlocal calls
        calls += 1
        msgs = []
        for idx, txt in numbered:
            if "weird automated echo" in txt:
                msgs.append({"idx": idx, "category": "junk", "clean_text": ""})
            else:
                msgs.append({"idx": idx, "category": "spec", "clean_text": txt})
        folder = (
            {"resolved_folder": "Dev", "status": "ok", "reason": "", "confidence": "low"}
            if calls == 1
            else {"resolved_folder": "y2", "status": "relocated", "reason": "chunk 2 evidence", "confidence": "high"}
        )
        return {"messages": msgs, "folder": folder}

    out = reprocess_jsonl_records(records, known_folders=("RAN", "y2"), dev_root=None, llm_fn=multi_llm)
    assert calls >= 2
    assert out["session_repro"]["resolved_folder"] == "y2"
    assert out["session_repro"]["folder_status"] == "relocated"
    img_rec = next(r for r in out["records"] if r.get("uuid") == "u_img")
    assert img_rec["message"]["content"][0]["type"] == "image"
    assert "repro" not in img_rec  # image + LLM junk -> passthrough, NOT fake "steering"


def test_backup_provenance_backfill_and_relocate_unreprocessed_provenance(tmp_path: Path) -> None:
    from gppu.sessions.registry import compare_transcript_copies, evidence_hash

    uid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    raw = [
        {"type": "user", "uuid": "u0", "parentUuid": None, "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:00Z", "message": {"role": "user", "content": "/clear"}},
        {"type": "user", "uuid": "u1", "parentUuid": "u0", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:05Z", "message": {"role": "user", "content": "Keep provenance safe"}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T10:00:10Z", "message": {"role": "assistant", "content": "Done"}},
    ]
    bak = _write_jsonl(tmp_path / "bak" / f"{uid}.jsonl", raw)

    # 1. Simulate a pre-provenance v2 reprocessed file (has backup_path, lacks source_hash/source_hashes)
    legacy_out = reprocess_jsonl_records(
        raw,
        known_folders=("RAN",),
        dev_root=None,
        backup_path=str(bak),
        llm_fn=lambda ctx, num, f, **kw: {
            "messages": [{"idx": num[0][0], "category": "spec", "clean_text": "Keep provenance safe."}],
            "folder": {"resolved_folder": "RAN", "status": "ok", "reason": "", "confidence": "high"},
        },
    )
    legacy_out["records"][-1]["repro"].pop("source_hash", None)
    legacy_out["records"][-1]["repro"].pop("source_hashes", None)
    fp = _write_jsonl(tmp_path / "local" / f"{uid}.jsonl", legacy_out["records"])

    def fail_if_llm_called(*_a, **_kw):
        raise AssertionError("provenance backfill must not invoke LLM")

    # dry_run leaves disk untouched
    dry = reprocess_jsonl_file(fp, dev_root=None, dry_run=True, llm_fn=fail_if_llm_called)
    assert dry["status"] == "ok"
    assert not read_jsonl_repro_meta(fp).get("source_hash")

    # real run backfills source_hash from backup_path with zero LLM calls
    up = reprocess_jsonl_file(fp, dev_root=None, dry_run=False, llm_fn=fail_if_llm_called)
    assert up["status"] == "ok"
    assert up["session_repro"]["source_hash"] == evidence_hash(raw)

    # second run now skips cleanly
    skip = reprocess_jsonl_file(fp, dev_root=None, dry_run=False, llm_fn=fail_if_llm_called)
    assert skip["status"] == "skipped_already_reprocessed"

    upgraded_parsed = parse_session_file(fp, keep_lines=True, strict=True)
    cmp_ok = compare_transcript_copies([
        {"source": "sd/raw.jsonl", "uid": uid, "harness": "cc", "records": raw},
        upgraded_parsed.to_copy_descriptor(source="local/repro.jsonl"),
    ])
    assert cmp_ok["status"] == "ready"
    assert cmp_ok["canonical_source"] == "local/repro.jsonl"

    # Mispointed backup (different session UID) must NOT forge provenance
    other_uid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    wrong_bak = _write_jsonl(tmp_path / "bak" / f"{other_uid}.jsonl", [
        {"type": "user", "uuid": "x1", "sessionId": other_uid, "cwd": r"D:\Dev", "message": {"role": "user", "content": "Other session"}},
    ])
    forged_records = [dict(r) for r in legacy_out["records"]]
    forged_records[-1] = {**forged_records[-1], "repro": {**forged_records[-1]["repro"], "backup_path": str(wrong_bak)}}
    forged_fp = _write_jsonl(tmp_path / "local_bad" / f"{uid}.jsonl", forged_records)
    res_bad = reprocess_jsonl_file(forged_fp, dev_root=None, llm_fn=fail_if_llm_called)
    assert res_bad["status"] == "skipped_already_reprocessed"

    # 2. relocate_claude_session_file on an UN-REPROCESSED file records provenance and still allows full repro later
    dev = tmp_path / "Dev"
    (dev / "RAN" / "Hosts").mkdir(parents=True)
    src_raw = _write_jsonl(tmp_path / "projects" / "D--Dev" / f"{uid}.jsonl", raw)
    mv = relocate_claude_session_file(src_raw, "RAN/Hosts", dev_root=dev, dry_run=False)
    assert mv["status"] == "moved"
    dst_reloc = Path(mv["dst"])
    reloc_parsed = parse_session_file(dst_reloc, keep_lines=True, strict=True)
    cmp_reloc = compare_transcript_copies([
        {"source": "sd/raw.jsonl", "uid": uid, "harness": "cc", "records": raw},
        reloc_parsed.to_copy_descriptor(source="local/reloc.jsonl"),
    ])
    assert cmp_reloc["status"] == "ready"
    assert cmp_reloc["canonical_source"] == "local/reloc.jsonl"

    # Full repro after relocate-only must NOT skip, and preserves pre-relocation provenance!
    res_after = reprocess_jsonl_file(
        dst_reloc,
        known_folders=("RAN", "RAN/Hosts"),
        dev_root=dev,
        llm_fn=lambda ctx, num, f, **kw: {
            "messages": [{"idx": num[0][0], "category": "spec", "clean_text": "Keep provenance safe."}],
            "folder": {"resolved_folder": "RAN/Hosts", "status": "ok", "reason": "", "confidence": "high"},
        },
    )
    assert res_after["status"] == "ok"
    assert res_after["removed_junk"] == 1
    assert res_after["session_repro"]["source_hash"] == evidence_hash(raw)
    final_parsed = parse_session_file(dst_reloc, keep_lines=True, strict=True)
    cmp_final = compare_transcript_copies([
        {"source": "sd/raw.jsonl", "uid": uid, "harness": "cc", "records": raw},
        reloc_parsed.to_copy_descriptor(source="sd/reloc_only.jsonl"),
        final_parsed.to_copy_descriptor(source="local/final.jsonl"),
    ])
    assert cmp_final["status"] == "ready"
    assert cmp_final["canonical_source"] == "local/final.jsonl"


def _spawn_lock_holder(lock_path: Path):
    """Spawn a tiny Python child process that holds an OS lock on `lock_path` until stdin closes."""
    import subprocess
    import sys

    code = (
        "import os, sys\n"
        "p = sys.argv[1]\n"
        "fd = os.open(p, os.O_RDWR | os.O_CREAT)\n"
        "if os.name == 'nt':\n"
        "    import msvcrt\n"
        "    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)\n"
        "else:\n"
        "    import fcntl\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "sys.stdout.write('LOCKED\\n'); sys.stdout.flush()\n"
        "sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    line = proc.stdout.readline().strip()
    assert line == "LOCKED", f"lock holder failed: {proc.stderr.read()}"
    return proc


def test_active_session_agy_presence_lock_and_summary_db_skip(tmp_path: Path) -> None:
    import sqlite3

    agy_root = tmp_path / "agy-cli"
    uid_locked = "11111111-2222-4333-8444-555555555501"
    uid_running = "11111111-2222-4333-8444-555555555502"
    uid_idle = "11111111-2222-4333-8444-555555555503"

    def _mk_agy(uid: str) -> Path:
        return _write_jsonl(
            agy_root / "brain" / uid / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T10:00:00Z", "content": "Add active session check"},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-08T10:01:00Z", "content": "Done"},
            ],
        )

    fp_locked = _mk_agy(uid_locked)
    fp_running = _mk_agy(uid_running)
    fp_idle = _mk_agy(uid_idle)

    # Create conversation_summaries.db with real schema: uid_running is RUNNING, uid_idle is empty status + not_fully_idle=0 (finished)
    sdb = agy_root / "conversation_summaries.db"
    con = sqlite3.connect(sdb)
    con.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', preview TEXT NOT NULL DEFAULT '', "
        "step_count INTEGER NOT NULL DEFAULT 0, workspace_uris TEXT NOT NULL DEFAULT '[]', "
        "parent_conversation_id TEXT NOT NULL DEFAULT '', nesting_depth INTEGER NOT NULL DEFAULT 0, "
        "last_modified_time TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', not_fully_idle NUMERIC NOT NULL DEFAULT 0)"
    )
    con.execute(
        "INSERT INTO conversation_summaries (conversation_id, title, status, not_fully_idle) VALUES (?, 'Active', 'CASCADE_RUN_STATUS_RUNNING', 1)",
        (uid_running,),
    )
    con.execute(
        "INSERT INTO conversation_summaries (conversation_id, title, status, not_fully_idle) VALUES (?, 'Idle', '', 0)",
        (uid_idle,),
    )
    con.commit()
    con.close()

    lock_file = agy_root / "presence" / f"{uid_locked}.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_bytes(b"")

    holder = _spawn_lock_holder(lock_file)
    try:
        active = discover_active_session_ids(home=tmp_path / "empty_home", agy_roots=[agy_root], check_processes=False, check_env=False)
        assert uid_locked in active and active[uid_locked].startswith("agy_presence_lock:")
        assert uid_running in active and active[uid_running].startswith("agy_summary:")
        assert uid_idle not in active

        def fail_llm(*args, **kwargs):
            raise AssertionError("LLM must not run on an active session")

        r1 = reprocess_jsonl_file(fp_locked, active_ids=active, llm_fn=fail_llm)
        assert r1["status"] == "skipped_active"
        assert r1["active_reason"].startswith("agy_presence_lock:")
        assert read_jsonl_repro_meta(fp_locked) is None

        r2 = reprocess_jsonl_file(fp_running, active_ids=active, llm_fn=fail_llm)
        assert r2["status"] == "skipped_active"
        assert r2["active_reason"].startswith("agy_summary:")

        # Idle session proceeds and backs up under agy/<uid>/transcript.jsonl
        bak_dir = tmp_path / "bak"
        r3 = reprocess_jsonl_file(
            fp_idle,
            backup_dir=bak_dir,
            active_ids=active,
            deterministic_only=True,
            dev_root=None,
        )
        assert r3["status"] == "ok"
        assert Path(r3["backup_path"]) == bak_dir / "agy" / uid_idle / "transcript.jsonl"
    finally:
        holder.stdin.close()
        holder.wait(timeout=5)

    # Once the presence lock is released, uid_locked is no longer active and can be reprocessed
    assert is_session_file_active(fp_locked, active_ids={}, check_processes=False, check_env=False) is None
    r1_after = reprocess_jsonl_file(fp_locked, active_ids={}, deterministic_only=True, dev_root=None)
    assert r1_after["status"] == "ok"


def test_active_session_claude_pid_codex_lock_and_toctou_guard(tmp_path: Path) -> None:
    claude_root = tmp_path / ".claude"
    uid_live = "22222222-2222-4222-8222-222222222201"
    uid_stale = "22222222-2222-4222-8222-222222222202"
    uid_race = "22222222-2222-4222-8222-222222222203"

    def _mk_cc(uid: str) -> Path:
        return _write_jsonl(
            claude_root / "projects" / "D--Dev" / f"{uid}.jsonl",
            [
                {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T08:00:00Z", "message": {"role": "user", "content": "/exit"}},
                {"type": "user", "uuid": "u2", "parentUuid": "u1", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T08:01:00Z", "message": {"role": "user", "content": "Build session guard"}},
                {"type": "assistant", "uuid": "a1", "parentUuid": "u2", "sessionId": uid, "cwd": r"D:\Dev", "timestamp": "2026-12-08T08:01:05Z", "message": {"role": "assistant", "content": "ok"}},
            ],
        )

    fp_live = _mk_cc(uid_live)
    fp_stale = _mk_cc(uid_stale)
    fp_race = _mk_cc(uid_race)

    # Live PID session file -> active; bogus dead PID -> stale (not active)
    sess_dir = claude_root / "sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)
    (sess_dir / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": uid_live}), encoding="utf-8"
    )
    (sess_dir / "99999999.json").write_text(
        json.dumps({"pid": 99999999, "sessionId": uid_stale}), encoding="utf-8"
    )

    active = discover_active_session_ids(home=tmp_path, check_processes=False, check_env=False)
    assert uid_live in active and active[uid_live] == f"claude_session_pid:{os.getpid()}"
    assert uid_stale not in active

    # Active Claude session is skipped by reprocess, relocate, AND override
    dev = tmp_path / "Dev"
    (dev / "RAN").mkdir(parents=True)
    assert reprocess_jsonl_file(fp_live, active_ids=active, deterministic_only=True, dev_root=dev)["status"] == "skipped_active"
    assert relocate_claude_session_file(fp_live, "RAN", dev_root=dev, active_ids=active)["status"] == "skipped_active"
    with pytest.raises(RuntimeError, match="active session"):
        set_jsonl_folder_override(fp_live, "RAN", active_ids=active)

    # Stale PID session processes normally
    assert reprocess_jsonl_file(fp_stale, active_ids=active, deterministic_only=True, dev_root=dev)["status"] == "ok"

    # Codex writer lock skips active Codex session
    codex_root = tmp_path / ".codex"
    uid_cx = "33333333-3333-4333-8333-333333333301"
    fp_cx = _write_jsonl(
        codex_root / "sessions" / "2026" / "12" / "08" / f"rollout-2026-12-08T10-00-00-{uid_cx}.jsonl",
        [
            {"type": "session_meta", "payload": {"id": uid_cx, "cwd": r"D:\Dev\RAN"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix lock"}]}},
        ],
    )
    cx_lock = codex_root / "thread-writer-locks" / f"{uid_cx}.lock"
    cx_lock.parent.mkdir(parents=True, exist_ok=True)
    cx_lock.write_bytes(b"")
    holder = _spawn_lock_holder(cx_lock)
    try:
        cx_res = reprocess_jsonl_file(fp_cx, active_ids={}, deterministic_only=True, dev_root=dev)
        assert cx_res["status"] == "skipped_active"
        assert cx_res["active_reason"].startswith("codex_writer_lock:")
    finally:
        holder.stdin.close()
        holder.wait(timeout=5)

    # Pre-write TOCTOU race guard: file modified concurrently during LLM call must abort write cleanly
    appended_turn = {
        "type": "user",
        "uuid": "u3-concurrent",
        "parentUuid": "a1",
        "sessionId": uid_race,
        "cwd": r"D:\Dev",
        "timestamp": "2026-12-08T08:05:00Z",
        "message": {"role": "user", "content": "Live concurrent turn from resumed session"},
    }

    def racy_llm(ctx, numbered, known, **kwargs):
        with fp_race.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(appended_turn) + "\n")
        return {
            "messages": [{"idx": numbered[0][0], "category": "spec", "clean_text": "Build session guard"}],
            "folder": {"resolved_folder": "RAN", "status": "relocated", "reason": "test", "confidence": "high"},
        }

    bak_race = tmp_path / "bak_race"
    r_race = reprocess_jsonl_file(
        fp_race,
        backup_dir=bak_race,
        known_folders=("RAN",),
        dev_root=dev,
        active_ids={},
        llm_fn=racy_llm,
    )
    assert r_race["status"] == "skipped_active"
    assert r_race["active_reason"] == "modified_during_repro"
    assert not bak_race.exists()
    # Concurrent user turn is completely preserved untouched!
    surviving_lines, _ = SessionHandler.read_lines(fp_race)
    assert any(r.get("uuid") == "u3-concurrent" for r in surviving_lines)
    assert read_jsonl_repro_meta(fp_race) is None

    # Batch roots: active session is reported in files_skipped_active and does NOT consume limit
    u_a = "44444444-4444-4444-8444-444444444401"
    u_b = "44444444-4444-4444-8444-444444444402"
    u_c = "44444444-4444-4444-8444-444444444403"
    batch_dir = tmp_path / "batch"
    base_ts = 1_765_000_000.0
    for idx, (u, offset) in enumerate(((u_a, 10.0), (u_b, 30.0), (u_c, 20.0))):
        bfp = _write_jsonl(
            batch_dir / f"{u}.jsonl",
            [
                {"type": "user", "uuid": "u1", "sessionId": u, "cwd": r"D:\Dev\RAN", "message": {"role": "user", "content": "continue"}},
                {"type": "assistant", "uuid": "a1", "sessionId": u, "cwd": r"D:\Dev\RAN", "message": {"role": "assistant", "content": "ok"}},
            ],
        )
        os.utime(bfp, (base_ts + offset, base_ts + offset))
    logs: list[str] = []
    batch_res = reprocess_jsonl_roots(
        [batch_dir],
        since="all",
        limit=2,
        min_age_minutes=0.0,
        deterministic_only=True,
        dev_root=dev,
        active_ids={u_b: "proc_open:cc:1234"},
        log=logs.append,
    )
    assert batch_res["files_processed"] == 2
    assert batch_res["files_skipped_active"] == 1
    assert batch_res["skipped_active"][0]["uid"] == u_b
    assert any("SKIP [active]" in line and u_b[:8] in line for line in logs)


def test_active_session_process_and_cmdline_filters() -> None:
    # Electron desktop helpers and our own Haiku `-p --no-session-persistence` subprocess are ignored
    assert _is_harness_cli_process("ChatGPT.exe", [r"C:\Program Files\WindowsApps\OpenAI.Codex\app\ChatGPT.exe", "--codex-update-attempt=519c2ced-8c2b-4408-aa59-6fe33780e8a2"]) is None
    assert _is_harness_cli_process("claude.exe", [r"C:\Program Files\WindowsApps\Claude_18\app\claude.exe"]) is None
    assert _is_harness_cli_process("claude.exe", ["claude", "-p", "--model", "haiku", "--no-session-persistence"]) is None
    assert _is_harness_cli_process("agy.EXE", [r"C:\Users\Alex\AppData\Local\agy\bin\agy.EXE", "--conversation=97bf149e-d420-4633-93b7-49fcb05e63b9"]) == "agy"
    assert _is_harness_cli_process("claude.exe", ["claude", "--resume", "97bf149e-d420-4633-93b7-49fcb05e63b9"]) == "cc"
    assert _is_harness_cli_process("codex.exe", ["codex", "resume", "97bf149e-d420-4633-93b7-49fcb05e63b9"]) == "cx"

    assert _extract_uuids_from_cmdline(["agy.EXE", "--conversation=97bf149e-d420-4633-93b7-49fcb05e63b9"]) == ["97bf149e-d420-4633-93b7-49fcb05e63b9"]
    assert _extract_uuids_from_cmdline(["codex", "resume", "97bf149e-d420-4633-93b7-49fcb05e63b9"]) == ["97bf149e-d420-4633-93b7-49fcb05e63b9"]
    assert _extract_uuids_from_cmdline(["ChatGPT.exe", "--codex-update-attempt=519c2ced-8c2b-4408-aa59-6fe33780e8a2"]) == []

    assert _extract_uuids_from_open_path(r"C:\Users\Alex\.gemini\antigravity-cli\presence\600139a8-856b-4eba-bd5f-31461a1cd999.lock") == ["600139a8-856b-4eba-bd5f-31461a1cd999"]
    assert _extract_uuids_from_open_path(r"C:\Users\Alex\.claude\projects\D--Dev\11111111-1111-4111-8111-111111111111.jsonl") == ["11111111-1111-4111-8111-111111111111"]
    assert _extract_uuids_from_open_path(r"C:\Users\Alex\.codex\tmp\arg0\519c2ced-8c2b-4408-aa59-6fe33780e8a2.tmp") == []


def test_repro_index_cache_hits_and_same_size_invalidation(tmp_path: Path, monkeypatch) -> None:
    import gppu.sessions.repro as repro_mod

    cache_db = tmp_path / "cache" / "repro_cache.sqlite"
    monkeypatch.setattr(repro_mod, "REPRO_CACHE_PATH", cache_db)

    uid = "77777777-7777-4777-8777-777777777777"
    uid_raw = "88888888-8888-4888-8888-888888888888"
    p_repro = _write_jsonl(
        tmp_path / f"{uid}.jsonl",
        [
            {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": uid, "cwd": r"D:\Dev\RAN", "timestamp": "2026-12-08T10:00:00Z", "message": {"role": "user", "content": "Show tasks per session"}, "repro": {"v": 2, "category": "spec", "changed": False}},
            {"type": "session-repro", "repro": {"version": 2, "mode": "full", "harness": "cc", "uid": uid, "title": "Tasks UI", "raw_cwd": r"D:\Dev\RAN", "canonical_folder": "RAN", "resolved_folder": "RAN", "folder_status": "ok", "counts": {"spec": 1}, "user_messages": 1, "removed_junk": 0}},
        ],
    )
    _write_jsonl(
        tmp_path / f"{uid_raw}.jsonl",
        [
            {"type": "user", "uuid": "r1", "sessionId": uid_raw, "cwd": r"D:\Dev\RAN", "message": {"role": "user", "content": "Unreprocessed file"}},
        ],
    )

    # 1. Cold scan populates cache for BOTH reprocessed and non-reprocessed files
    rep1 = query_jsonl_folder_report([tmp_path], cache_path=cache_db)
    msgs1 = query_jsonl_messages([tmp_path], categories=("spec",), cache_path=cache_db)
    assert [s["resolved_folder"] for s in rep1["sessions"]] == ["RAN"]
    assert len(msgs1) == 1 and msgs1[0]["clean_text"] == "Show tasks per session"
    assert isinstance(msgs1[0]["ts"], datetime)

    # 2. Warm scan MUST NOT open or tail-read any file on disk!
    def fail_read(*args, **kwargs):
        raise AssertionError("warm cache hit must not reread jsonl from disk")

    monkeypatch.setattr(repro_mod, "read_jsonl_repro_meta", fail_read)
    monkeypatch.setattr(repro_mod, "extract_jsonl_messages", fail_read)
    rep2 = query_jsonl_folder_report([tmp_path], cache_path=cache_db)
    msgs2 = query_jsonl_messages([tmp_path], categories=("spec",), cache_path=cache_db)
    assert rep2["sessions"][0]["resolved_folder"] == "RAN"
    assert len(msgs2) == 1 and msgs2[0]["clean_text"] == "Show tasks per session"
    assert isinstance(msgs2[0]["ts"], datetime)

    # 3. Same-length folder override ("RAN" -> "IoT") with preserve_mtime=True invalidates cache cleanly
    monkeypatch.undo()
    monkeypatch.setattr(repro_mod, "REPRO_CACHE_PATH", cache_db)
    set_jsonl_folder_override(p_repro, "IoT", preserve_mtime=True, active_ids={})
    rep3 = query_jsonl_folder_report([tmp_path], cache_path=cache_db)
    assert rep3["sessions"][0]["resolved_folder"] == "IoT"
    assert rep3["sessions"][0]["folder_status"] == "override"
