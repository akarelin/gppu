from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gppu.sessions.registry import (
    compare_transcript_copies,
    cwd_from_path,
    diff_transcript_copies,
    evidence_hash,
    host_from_path,
    merge_transcript_records,
    normalize_harness,
    normalize_session_uid,
    parse_session_file,
    reconstruct_session,
    valid_session_time,
)


def test_normalize_session_uid_and_harness_aliases():
    assert normalize_session_uid("cc-B2B1912E-CB1B-48C1-B13A-C6934EF35AC2") == (
        "b2b1912e-cb1b-48c1-b13a-c6934ef35ac2",
        None,
        False,
        "cc-B2B1912E-CB1B-48C1-B13A-C6934EF35AC2",
    )
    assert normalize_session_uid(
        "cc-c0669408-536e-4624-babb-8011533d79a7__subagent-a3161aaeb973ed2c9"
    ) == (
        "a3161aaeb973ed2c9",
        "c0669408-536e-4624-babb-8011533d79a7",
        True,
        "cc-c0669408-536e-4624-babb-8011533d79a7__subagent-a3161aaeb973ed2c9",
    )
    assert normalize_session_uid(
        "c0669408-536e-4624-babb-8011533d79a7#agent-ainventory-deadbeef"
    ) == (
        "ainventory-deadbeef",
        "c0669408-536e-4624-babb-8011533d79a7",
        True,
        "c0669408-536e-4624-babb-8011533d79a7#agent-ainventory-deadbeef",
    )
    assert normalize_session_uid("agent-a9988") == ("a9988", None, True, "agent-a9988")
    assert normalize_session_uid("plain-id") == ("plain-id", None, False, None)

    assert normalize_harness("claude-code") == "cc"
    assert normalize_harness("claude-code-subagent") == "cc"
    assert normalize_harness("codex") == "cx"
    assert normalize_harness("hs") == "hermes"
    assert normalize_harness("ov-bot") == "openviking"
    assert normalize_harness("agy") == "agy"
    assert normalize_harness(None) is None


def test_valid_session_time_and_path_extractors():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    assert valid_session_time("2026-10-16T10:00:00Z", now=now) == datetime(2026, 10, 16, 10, 0, tzinfo=UTC)
    assert valid_session_time("2050-09-07T07:00:00Z", now=now) is None
    assert valid_session_time("1999-01-01T00:00:00Z", now=now) is None

    assert cwd_from_path("/mnt/S1/SD.agents/dotClaude/projects/D--Dev-RAN/abc.jsonl") == "D--Dev-RAN"
    assert cwd_from_path("/home/alex/.claude/projects/-home-alex-RAN/subagents/agent-1.jsonl") == "-home-alex-RAN"
    assert cwd_from_path("/mnt/S1/SD.agents/dotCodex/sessions/2026/12/08/r.jsonl") is None

    known = {"alex-mac": "alex-mac", "alex-pc": "Alex-PC"}
    assert host_from_path("file://Alex-PC/D:/Lake/Codex-alex-mac/sessions/r.jsonl", known) == "alex-mac"
    assert host_from_path("file://Alex-PC/D:/Lake/unknown/r.jsonl", known) is None
    assert host_from_path("/mnt/S1/Archive/260729 Alex-Mac/foo.jsonl", known) == "alex-mac"
    # Regression: UUID filenames and dated project folders must never be misparsed as hostnames
    assert host_from_path("C:/.cache/gsck/34429416-ab0d-4569-8618-aa08147c669c.jsonl") is None
    assert host_from_path("/tmp/260729-ab0d-4569-8618-aa08147c669c.jsonl") is None
    assert host_from_path("/tmp/991399-badhost/foo.jsonl") is None
    assert host_from_path(r"D:\Projects\12\261201 Game Studio Creation Kit\game-dev-kit\foo.jsonl") is None
    assert host_from_path(r"D:\Projects\12\261201-Game-Studio-Creation-Kit\foo.jsonl") is None
    assert host_from_path(r"D:\Projects\12\261201-alex-mac\foo.jsonl", known) is None
    assert host_from_path("dotClaude/projects/D--Projects-12-261201-Game-Studio-Creation-Kit/04cba189-ab71-4f06-99e7-a711244bc069.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/261201-Game-Studio-Creation-Kit/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/261201 Game Studio Creation Kit/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/261201-Game-Studio/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/261201-suno-batch/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/261201-backup/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/261201-sessions/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/Claude-Code/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/Claude-Desktop/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/Codex-sessions/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/Codex-CLI/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/Claude-backup/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/260729 Alex-Mac/foo.jsonl") == "Alex-Mac"
    assert host_from_path("/mnt/S1/Archive/260729 iot/foo.jsonl") == "iot"
    assert host_from_path("/mnt/S1/Archive/Codex-alex-pc/foo.jsonl") == "alex-pc"
    assert host_from_path("/mnt/S1/Archive/260729 Alex-Mac/projects/D--Dev-RAN/foo.jsonl") == "Alex-Mac"
    assert host_from_path("file://s1/Lake/Archive/260729 Alex-Mac.zip") == "Alex-Mac"


def test_reconstruct_session_merges_multi_store_evidence_and_preserves_human_name():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    existing = {
        "kind": None,
        "data": {"topic": "short", "turns": 2, "models": ["claude-sonnet"]},
        "meta": {"display_name": "Alex custom title", "named": "short", "stores": ["everything"]},
        "span_start": "2026-12-07T10:00:00Z",
        "span_end": "2026-12-07T10:05:00Z",
    }
    obs = [
        {
            "source": "timeline",
            "source_id": "timeline:s1",
            "harness": "claude",
            "host": "Alex-PC",
            "began_at": "2026-12-07T09:50:00Z",
            "ended_at": "2050-09-07T07:00:00Z",  # bogus date ignored
            "title": "Timeline title",
            "raw_uid": "cc-s1",
        },
        {
            "source": "sd_agents",
            "source_id": "dotClaude/projects/D--Dev-RAN/s1.jsonl",
            "harness": "cc",
            "topic": "Longer original human prompt from transcript",
            "turns": 12,
            "messages": 34,
            "human": 6,
            "models": ["claude-opus-5-5"],
            "began_at": "2026-12-07T10:00:00Z",
            "ended_at": "2026-12-07T11:30:00Z",
            "relation": "canonical",
            "source_root": "dotClaude/projects",
        },
    ]
    rec = reconstruct_session("s1", existing, obs, now=now)
    assert rec["harness"] == "cc"
    assert rec["span_start"] == datetime(2026, 12, 7, 9, 50, tzinfo=UTC)
    assert rec["span_end"] == datetime(2026, 12, 7, 11, 30, tzinfo=UTC)
    assert rec["data"]["turns"] == 12
    assert rec["data"]["messages"] == 34
    assert rec["data"]["human"] == 6
    assert rec["data"]["topic"] == "Longer original human prompt from transcript"
    assert rec["data"]["cwd"] == "D--Dev-RAN"
    assert rec["data"]["host"] == "Alex-PC"
    assert rec["data"]["models"] == ["claude-opus-5-5", "claude-sonnet"]
    assert rec["data"]["copy_status"] == "ready"
    assert rec["meta"]["display_name"] == "Alex custom title"
    assert rec["meta"]["aliases"] == ["cc-s1"]
    assert set(rec["meta"]["stores"]) == {"everything", "sd_agents", "timeline"}


def test_reconstruct_session_keeps_ambiguous_hosts_unset():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    obs = [
        {"source": "timeline", "source_id": "t1", "host": "Alex-PC"},
        {"source": "timeline", "source_id": "t2", "host": "alex-mac"},
    ]
    rec = reconstruct_session("s2", None, obs, now=now)
    assert "host" not in rec["data"]
    assert rec["meta"]["hosts"] == ["Alex-PC", "alex-mac"]


def test_compare_transcript_copies_prefix_identical_conversion_and_conflict():
    r1 = {"type": "user", "sessionId": "s1", "uuid": "u1", "message": {"role": "user", "content": "hi"}}
    r2 = {"type": "assistant", "sessionId": "s1", "uuid": "u2", "message": {"role": "assistant", "content": "yo"}}
    r_alt = {"type": "assistant", "sessionId": "s1", "uuid": "u2x", "message": {"role": "assistant", "content": "diverged"}}

    ready = compare_transcript_copies(
        [
            {"source": "a.jsonl", "uid": "s1", "harness": "cc", "records": [r1], "content_hash": evidence_hash([r1])},
            {"source": "b.jsonl", "uid": "s1", "harness": "cc", "records": [r1, r2], "content_hash": evidence_hash([r1, r2])},
            {"source": "c.jsonl", "uid": "s1", "harness": "cc", "records": [r1, r2], "content_hash": evidence_hash([r1, r2])},
        ]
    )
    assert ready["status"] == "ready"
    assert ready["canonical_source"] == "c.jsonl"
    rels = {c["source"]: c["relation"] for c in ready["copies"]}
    assert rels == {"a.jsonl": "prefix", "b.jsonl": "identical", "c.jsonl": "canonical"}

    conflict = compare_transcript_copies(
        [
            {"source": "a.jsonl", "uid": "s1", "harness": "cc", "records": [r1, r2]},
            {"source": "b.jsonl", "uid": "s1", "harness": "cc", "records": [r1, r_alt]},
        ]
    )
    assert conflict["status"] == "conflict"
    assert conflict["canonical_source"] == ""
    assert any(c["relation"] == "conflict" for c in conflict["copies"])

    # Codex legacy vs paginated Desktop conversion
    cx_old = [
        {"type": "session_meta", "timestamp": "2026-12-08T01:00:00Z", "payload": {"id": "cx1", "history_mode": "legacy"}},
        {"type": "response_item", "timestamp": "2026-12-08T01:01:00Z", "payload": {"type": "message", "role": "user", "content": "hi"}},
    ]
    cx_new = [
        {"type": "session_meta", "ordinal": 0, "timestamp": "2026-12-08T01:00:00Z", "payload": {"id": "cx1", "history_mode": "paginated", "session_id": "cx1"}},
        {"type": "response_item", "ordinal": 1, "timestamp": "2026-12-08T01:01:00Z", "payload": {"type": "message", "role": "user", "content": "hi"}},
    ]
    conv = compare_transcript_copies(
        [
            {"source": "old.jsonl", "uid": "cx1", "harness": "cx", "records": cx_old},
            {"source": "new.jsonl", "uid": "cx1", "harness": "cx", "records": cx_new},
        ]
    )
    assert conv["status"] == "ready"
    assert conv["canonical_source"] == "new.jsonl"
    assert {c["source"]: c["relation"] for c in conv["copies"]} == {
        "old.jsonl": "native_format_conversion",
        "new.jsonl": "canonical",
    }


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def test_parse_session_file_cc_cx_subagents_and_incremental(tmp_path: Path):
    cc_path = _write_jsonl(
        tmp_path / "D--Dev-RAN" / "11111111-1111-1111-1111-111111111111.jsonl",
        [
            {
                "type": "user",
                "sessionId": "11111111-1111-1111-1111-111111111111",
                "uuid": "m1",
                "timestamp": "2026-12-08T10:00:00Z",
                "message": {"role": "user", "content": "Build the cleaner"},
            },
            {
                "type": "assistant",
                "sessionId": "11111111-1111-1111-1111-111111111111",
                "uuid": "m2",
                "timestamp": "2026-12-08T10:01:00Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-opus-4-6",
                    "content": [{"type": "text", "text": "Done."}],
                },
            },
        ],
    )
    parsed = parse_session_file(cc_path, keep_lines=True, keep_messages=True, strict=True)
    assert parsed.harness == "cc"
    assert parsed.uid == "11111111-1111-1111-1111-111111111111"
    assert parsed.turns == 2
    assert parsed.typed_topic == "Build the cleaner"
    assert parsed.human_messages == ("Build the cleaner",)
    assert parsed.ignored_prompts == ()
    assert parsed.cwd == "D--Dev-RAN"
    assert parsed.models == ("claude-opus-4-6",)
    assert parsed.line_count == 2
    assert len(parsed.lines) == 2
    assert len(parsed.messages) == 2
    assert parsed.content_hash and parsed.content_hash.startswith("sha256:")

    # Incremental read from end_bytes returns 0 lines when unchanged (non-strict)
    delta = parse_session_file(
        cc_path,
        offset_bytes=parsed.end_bytes,
        offset_lines=parsed.line_count,
        harness=parsed.harness,
        uid=parsed.uid,
        strict=False,
    )
    assert delta.line_count == 0
    assert delta.end_bytes == parsed.end_bytes

    # Codex legacy subagent format (thread_source + parent_thread_id)
    cx_child = _write_jsonl(
        tmp_path / "child.jsonl",
        [
            {
                "type": "session_meta",
                "timestamp": "2026-12-08T11:00:00Z",
                "payload": {"id": "child-1", "thread_source": "subagent", "parent_thread_id": "root-1"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-08T11:01:00Z",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "/exit"}]},
            },
        ],
    )
    cx_parsed = parse_session_file(cx_child, strict=True)
    assert cx_parsed.harness == "cx"
    assert cx_parsed.uid == "child-1"
    assert cx_parsed.parent_uid == "root-1"
    assert cx_parsed.subagent is True
    assert cx_parsed.typed_topic == ""
    assert cx_parsed.ignored_prompts == ("/exit",)

    # Empty & unrecognized files raise in strict mode, return cleanly in non-strict mode
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        parse_session_file(empty, strict=True)
    assert parse_session_file(empty, strict=False).line_count == 0

    garbage = _write_jsonl(tmp_path / "garbage.jsonl", [{"hello": "world"}])
    with pytest.raises(ValueError, match="no harness"):
        parse_session_file(garbage, strict=True)
    assert parse_session_file(garbage, strict=False).harness is None


def test_diff_and_merge_transcript_records():
    r1 = {"type": "user", "sessionId": "s1", "uuid": "u1", "timestamp": "2026-12-08T10:00:00Z", "message": {"role": "user", "content": "hi"}}
    r2a = {"type": "assistant", "sessionId": "s1", "uuid": "u2a", "timestamp": "2026-12-08T10:01:00Z", "message": {"role": "assistant", "content": "branch A"}}
    r2b = {"type": "assistant", "sessionId": "s1", "uuid": "u2b", "timestamp": "2026-12-08T10:02:00Z", "message": {"role": "assistant", "content": "branch B"}}

    diff = diff_transcript_copies(
        [
            {"source": "a.jsonl", "uid": "s1", "harness": "cc", "records": [r1, r2a]},
            {"source": "b.jsonl", "uid": "s1", "harness": "cc", "records": [r1, r2b]},
        ]
    )
    assert diff["status"] == "conflict"
    conf = next(c for c in diff["copies"] if c["relation"] == "conflict")
    assert conf["divergence"]["first_diff_line"] == 2
    assert conf["divergence"]["common_prefix_lines"] == 1

    # Merge diverged copies of same session keeps common prefix + both unique branches without duplicating r1
    merged_same = merge_transcript_records("cc", [r1, r2a], [r1, r2b], same_session=True)
    assert [r["uuid"] for r in merged_same] == ["u1", "u2a", "u2b"]

    # Merge two distinct Claude sessions rewrites sessionId on appended records to target_uid
    other = {"type": "user", "sessionId": "s2", "uuid": "u3", "timestamp": "2026-12-08T10:05:00Z", "message": {"role": "user", "content": "continued"}}
    combined = merge_transcript_records("cc", [r1, r2a], [other], target_uid="s1", same_session=False)
    assert [r["uuid"] for r in combined] == ["u1", "u2a", "u3"]
    assert all(r["sessionId"] == "s1" for r in combined)

    # Combine two paginated Codex sessions skips duplicate session_meta and renumbers ordinal
    cx_a = [
        {"type": "session_meta", "ordinal": 0, "timestamp": "2026-12-08T01:00:00Z", "payload": {"id": "cx1", "history_mode": "paginated"}},
        {"type": "response_item", "ordinal": 1, "timestamp": "2026-12-08T01:01:00Z", "payload": {"type": "message", "role": "user", "content": "one"}},
    ]
    cx_b = [
        {"type": "session_meta", "ordinal": 0, "timestamp": "2026-12-08T02:00:00Z", "payload": {"id": "cx2", "history_mode": "paginated"}},
        {"type": "response_item", "ordinal": 1, "timestamp": "2026-12-08T02:01:00Z", "payload": {"type": "message", "role": "user", "content": "two"}},
    ]
    cx_combined = merge_transcript_records("cx", cx_a, cx_b, target_uid="cx1", same_session=False)
    assert len(cx_combined) == 3
    assert [r["ordinal"] for r in cx_combined] == [0, 1, 2]
    assert sum(1 for r in cx_combined if r["type"] == "session_meta") == 1


def test_compare_transcript_copies_repro_supersedes_raw_and_flags_diverged_raw(tmp_path: Path):
    from gppu.sessions.repro import reprocess_jsonl_records, set_jsonl_folder_override

    uid = "12121212-1212-4121-8121-121212121212"
    raw_records = [
        {"type": "user", "sessionId": uid, "uuid": "u0", "parentUuid": None, "cwd": r"D:\Dev\RAN", "timestamp": "2026-12-08T10:00:00Z", "message": {"role": "user", "content": "/clear"}},
        {"type": "user", "sessionId": uid, "uuid": "u1", "parentUuid": "u0", "cwd": r"D:\Dev\RAN", "timestamp": "2026-12-08T10:00:05Z", "message": {"role": "user", "content": "Build repor tracking"}},
        {"type": "assistant", "sessionId": uid, "uuid": "a1", "parentUuid": "u1", "cwd": r"D:\Dev\RAN", "timestamp": "2026-12-08T10:00:10Z", "message": {"role": "assistant", "content": "Done"}},
        {"type": "user", "sessionId": uid, "uuid": "u2", "parentUuid": "a1", "cwd": r"D:\Dev\RAN", "timestamp": "2026-12-08T10:00:15Z", "message": {"role": "user", "content": "/exit"}},
        {"type": "user", "sessionId": uid, "uuid": "u3", "parentUuid": "u2", "cwd": r"D:\Dev\RAN", "timestamp": "2026-12-08T10:00:16Z", "message": {"role": "user", "content": "<command-name>/status</command-name>"}},
    ]
    raw_hash = evidence_hash(raw_records)

    def fake_llm(ctx, numbered, folders, *, model="haiku"):
        return {
            "messages": [{"idx": numbered[0][0], "category": "spec", "clean_text": "Build repro tracking."}],
            "folder": {"resolved_folder": "RAN", "status": "ok", "reason": "", "confidence": "high"},
        }

    repro_out = reprocess_jsonl_records(raw_records, known_folders=("RAN",), dev_root=None, llm_fn=fake_llm)
    repro_records = repro_out["records"]
    assert len(repro_records) < len(raw_records)  # junk removed -> reprocessed copy has fewer lines than raw!
    assert repro_out["session_repro"]["source_hash"] == raw_hash
    assert raw_hash in repro_out["session_repro"]["source_hashes"]

    # 1. Clean supersede: reprocessed copy (shorter) vs untouched raw mirror (longer) -> ready, repro canonical, raw superseded
    clean = compare_transcript_copies(
        [
            {"source": "sd_agents/raw.jsonl", "uid": uid, "harness": "cc", "records": raw_records, "content_hash": raw_hash},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cc", "records": repro_records, "content_hash": evidence_hash(repro_records)},
        ]
    )
    assert clean["status"] == "ready"
    assert clean["canonical_source"] == "local/repro.jsonl"
    assert {c["source"]: c["relation"] for c in clean["copies"]} == {
        "local/repro.jsonl": "canonical",
        "sd_agents/raw.jsonl": "superseded",
    }

    # Also works when content_hash is omitted from copy descriptors
    clean_no_hash = compare_transcript_copies(
        [
            {"source": "sd_agents/raw.jsonl", "uid": uid, "harness": "cc", "records": raw_records},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
        ]
    )
    assert clean_no_hash["status"] == "ready"
    assert clean_no_hash["canonical_source"] == "local/repro.jsonl"
    assert {c["source"]: c["relation"] for c in clean_no_hash["copies"]} == {
        "local/repro.jsonl": "canonical",
        "sd_agents/raw.jsonl": "superseded",
    }

    # 2. 3-copy transitive case: older raw prefix (even with more lines than repro!) + raw + repro -> all ready!
    raw_prefix = raw_records[:4]
    assert len(raw_prefix) > len(repro_records)
    three_way = compare_transcript_copies(
        [
            {"source": "archive/prefix.jsonl", "uid": uid, "harness": "cc", "records": raw_prefix},
            {"source": "sd_agents/raw.jsonl", "uid": uid, "harness": "cc", "records": raw_records},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
        ]
    )
    assert three_way["status"] == "ready"
    assert three_way["canonical_source"] == "local/repro.jsonl"
    assert {c["source"]: c["relation"] for c in three_way["copies"]} == {
        "local/repro.jsonl": "canonical",
        "sd_agents/raw.jsonl": "superseded",
        "archive/prefix.jsonl": "superseded",
    }

    # 3. Resumed after repro + second repro: supersedes untouched raw, synced pre-resume repro, and pre-repro resumed copy
    new_turn = {"type": "user", "sessionId": uid, "uuid": "u4", "parentUuid": "a1", "cwd": r"D:\Dev\RAN", "timestamp": "2026-12-08T10:05:00Z", "message": {"role": "user", "content": "continue"}}
    resumed_before_repro2 = [*repro_records, new_turn]
    # Before second repro: resumed copy supersedes raw and has pre-resume repro as prefix
    resumed_cmp = compare_transcript_copies(
        [
            {"source": "sd_agents/raw.jsonl", "uid": uid, "harness": "cc", "records": raw_records},
            {"source": "sd_agents/repro1.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
            {"source": "local/resumed.jsonl", "uid": uid, "harness": "cc", "records": resumed_before_repro2},
        ]
    )
    assert resumed_cmp["status"] == "ready"
    assert resumed_cmp["canonical_source"] == "local/resumed.jsonl"
    assert {c["source"]: c["relation"] for c in resumed_cmp["copies"]} == {
        "local/resumed.jsonl": "canonical",
        "sd_agents/repro1.jsonl": "prefix",
        "sd_agents/raw.jsonl": "superseded",
    }

    repro2_out = reprocess_jsonl_records(resumed_before_repro2, known_folders=("RAN",), dev_root=None, deterministic_only=True)
    repro2_records = repro2_out["records"]
    assert repro2_out["session_repro"]["source_hash"] == raw_hash
    repro2_cmp = compare_transcript_copies(
        [
            {"source": "sd_agents/raw.jsonl", "uid": uid, "harness": "cc", "records": raw_records},
            {"source": "sd_agents/repro1.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
            {"source": "local/repro2.jsonl", "uid": uid, "harness": "cc", "records": repro2_records},
        ]
    )
    assert repro2_cmp["status"] == "ready"
    assert repro2_cmp["canonical_source"] == "local/repro2.jsonl"
    assert {c["source"]: c["relation"] for c in repro2_cmp["copies"]} == {
        "local/repro2.jsonl": "canonical",
        "sd_agents/repro1.jsonl": "superseded",
        "sd_agents/raw.jsonl": "superseded",
    }

    # 4. Manual folder override preserves provenance against both raw and pre-override reprocessed mirrors
    ov_path = _write_jsonl(tmp_path / f"{uid}.jsonl", repro_records)
    set_jsonl_folder_override(ov_path, "RAN/Hosts")
    ov_parsed = parse_session_file(ov_path, keep_lines=True, compute_hash=True, strict=True)
    ov_cmp = compare_transcript_copies(
        [
            {"source": "sd_agents/raw.jsonl", "uid": uid, "harness": "cc", "records": raw_records},
            {"source": "sd_agents/repro1.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
            ov_parsed.to_copy_descriptor(source="local/overridden.jsonl"),
        ]
    )
    assert ov_cmp["status"] == "ready"
    assert ov_cmp["canonical_source"] == "local/overridden.jsonl"

    # 5. Diverged raw copy with newer turns NOT covered by source_hash MUST STILL flag conflict!
    raw_with_newer_turn = [
        *raw_records,
        {"type": "user", "sessionId": uid, "uuid": "u_mac", "parentUuid": "u3", "cwd": "/Users/alex/RAN", "timestamp": "2026-12-08T10:10:00Z", "message": {"role": "user", "content": "New turn on alex-mac"}},
    ]
    diverged_newer = diff_transcript_copies(
        [
            {"source": "sd_agents/raw_newer.jsonl", "uid": uid, "harness": "cc", "records": raw_with_newer_turn},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
        ]
    )
    assert diverged_newer["status"] == "conflict"
    assert diverged_newer["canonical_source"] == ""
    assert any(c["relation"] == "conflict" and "divergence" in c for c in diverged_newer["copies"])

    # 6. Diverged raw copy with edited content (same length or shorter) MUST STILL flag conflict!
    raw_edited = [dict(r) for r in raw_records]
    raw_edited[2] = {**raw_edited[2], "message": {"role": "assistant", "content": "Different reply"}}
    diverged_edit = compare_transcript_copies(
        [
            {"source": "sd_agents/raw_edited.jsonl", "uid": uid, "harness": "cc", "records": raw_edited},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
        ]
    )
    assert diverged_edit["status"] == "conflict"
    assert diverged_edit["canonical_source"] == ""

    # 7. Two independently reprocessed copies from the same raw ancestor that differ MUST flag conflict!
    repro_alt = reprocess_jsonl_records(
        raw_records,
        known_folders=("RAN",),
        dev_root=None,
        llm_fn=lambda ctx, num, f, **kw: {
            "messages": [{"idx": num[0][0], "category": "decision", "clean_text": "Build repro tracking now."}],
            "folder": {"resolved_folder": "RAN", "status": "ok", "reason": "", "confidence": "high"},
        },
    )["records"]
    dual_repro_conflict = compare_transcript_copies(
        [
            {"source": "sd_agents/raw.jsonl", "uid": uid, "harness": "cc", "records": raw_records},
            {"source": "pc/repro.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
            {"source": "mac/repro.jsonl", "uid": uid, "harness": "cc", "records": repro_alt},
        ]
    )
    assert dual_repro_conflict["status"] == "conflict"
    assert dual_repro_conflict["canonical_source"] == ""

    # 8. Mismatched session identity MUST flag conflict even if provenance hash matches!
    wrong_uid = compare_transcript_copies(
        [
            {"source": "sd_agents/raw.jsonl", "uid": "other-uid", "harness": "cc", "records": raw_records},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cc", "records": repro_records},
        ]
    )
    assert wrong_uid["status"] == "conflict"

    # 9. merge_transcript_records(..., same_session=True) keeps reprocessed copy without resurrecting junk,
    #    while diverged raw copy still merges its unseen turn!
    merged_clean = merge_transcript_records("cc", repro_records, raw_records, same_session=True)
    assert merged_clean == repro_records
    merged_rev = merge_transcript_records("cc", raw_records, repro_records, same_session=True)
    assert merged_rev == repro_records
    merged_diverged = merge_transcript_records("cc", repro_records, raw_with_newer_turn, same_session=True)
    assert any(r.get("uuid") == "u_mac" for r in merged_diverged)

    # 10. reconstruct_session recognizes "superseded" as a transcript copy (copy_status="ready")
    rec = reconstruct_session(
        uid,
        None,
        [{"source": "sd_agents", "source_id": "raw.jsonl", "harness": "cc", "relation": "superseded"}],
        now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
    )
    assert rec["data"]["copy_status"] == "ready"


def test_compare_transcript_copies_reprocessed_paginated_codex_vs_raw():
    from gppu.sessions.repro import reprocess_jsonl_records

    uid = "34343434-3434-4343-8343-343434343434"
    cx_raw = [
        {"ordinal": 0, "timestamp": "2026-12-08T11:00:00Z", "type": "session_meta", "payload": {"id": uid, "cwd": "/Users/alex/RAN", "history_mode": "paginated"}},
        {"ordinal": 1, "timestamp": "2026-12-08T11:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "/clear"}},
        {"ordinal": 2, "timestamp": "2026-12-08T11:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "/clear"}]}},
        {"ordinal": 3, "timestamp": "2026-12-08T11:00:05Z", "type": "event_msg", "payload": {"type": "user_message", "message": "continue"}},
        {"ordinal": 4, "timestamp": "2026-12-08T11:00:05Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue"}]}},
        {"ordinal": 5, "timestamp": "2026-12-08T11:00:09Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done"}]}},
    ]
    cx_repro = reprocess_jsonl_records(cx_raw, dev_root=None, deterministic_only=True)["records"]
    assert len(cx_repro) < len(cx_raw)

    ready = compare_transcript_copies(
        [
            {"source": "sd/raw.jsonl", "uid": uid, "harness": "cx", "records": cx_raw},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cx", "records": cx_repro},
        ]
    )
    assert ready["status"] == "ready"
    assert ready["canonical_source"] == "local/repro.jsonl"
    assert {c["source"]: c["relation"] for c in ready["copies"]} == {
        "local/repro.jsonl": "canonical",
        "sd/raw.jsonl": "superseded",
    }

    # Newer turn in raw Codex mirror still conflicts!
    cx_raw_newer = [
        *cx_raw,
        {"ordinal": 6, "timestamp": "2026-12-08T11:10:00Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Extra turn"}]}},
    ]
    conflict = compare_transcript_copies(
        [
            {"source": "sd/raw_newer.jsonl", "uid": uid, "harness": "cx", "records": cx_raw_newer},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cx", "records": cx_repro},
        ]
    )
    assert conflict["status"] == "conflict"
    assert conflict["canonical_source"] == ""

    # Legacy Codex with omitted turn_context lines (longer raw line count!) + paginated + reprocessed -> all ready!
    cx_legacy_ctx = [
        {"timestamp": "2026-12-08T11:00:00Z", "type": "session_meta", "payload": {"id": uid, "cwd": "/Users/alex/RAN"}},
        {"timestamp": "2026-12-08T11:00:01Z", "type": "turn_context", "payload": {"cwd": "/Users/alex/RAN"}},
        {"timestamp": "2026-12-08T11:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "/clear"}},
        {"timestamp": "2026-12-08T11:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "/clear"}]}},
        {"timestamp": "2026-12-08T11:00:04Z", "type": "turn_context", "payload": {"cwd": "/Users/alex/RAN"}},
        {"timestamp": "2026-12-08T11:00:05Z", "type": "event_msg", "payload": {"type": "user_message", "message": "continue"}},
        {"timestamp": "2026-12-08T11:00:05Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue"}]}},
        {"timestamp": "2026-12-08T11:00:09Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done"}]}},
    ]
    assert len(cx_legacy_ctx) > len(cx_raw)
    ctx_ready = compare_transcript_copies(
        [
            {"source": "archive/legacy.jsonl", "uid": uid, "harness": "cx", "records": cx_legacy_ctx},
            {"source": "sd/raw.jsonl", "uid": uid, "harness": "cx", "records": cx_raw},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cx", "records": cx_repro},
        ]
    )
    assert ctx_ready["status"] == "ready"
    assert ctx_ready["canonical_source"] == "local/repro.jsonl"
    assert {c["source"]: c["relation"] for c in ctx_ready["copies"]} == {
        "local/repro.jsonl": "canonical",
        "sd/raw.jsonl": "superseded",
        "archive/legacy.jsonl": "superseded",
    }
    # Merging paginated Codex with legacy Codex that only differs by omitted turn_context keeps paginated verbatim
    assert merge_transcript_records("cx", cx_raw, cx_legacy_ctx, same_session=True) == cx_raw

    # Legacy Codex with an EXTRA uncovered turn beyond paginated MUST still flag conflict!
    cx_legacy_extra = [
        *cx_legacy_ctx,
        {"timestamp": "2026-12-08T11:12:00Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Uncovered turn"}]}},
    ]
    ctx_conflict = compare_transcript_copies(
        [
            {"source": "archive/legacy_extra.jsonl", "uid": uid, "harness": "cx", "records": cx_legacy_extra},
            {"source": "sd/raw.jsonl", "uid": uid, "harness": "cx", "records": cx_raw},
            {"source": "local/repro.jsonl", "uid": uid, "harness": "cx", "records": cx_repro},
        ]
    )
    assert ctx_conflict["status"] == "conflict"

    # Malformed and cyclic provenance hashes must never crash or falsely supersede
    bad_a = [{"type": "user", "sessionId": uid, "uuid": "m1", "message": {"role": "user", "content": "A"}}, {"type": "session-repro", "repro": {"source_hash": None, "source_hashes": "bad"}}]
    bad_b = [{"type": "user", "sessionId": uid, "uuid": "m1", "message": {"role": "user", "content": "B"}}, {"type": "session-repro", "repro": "not-a-map"}]
    assert compare_transcript_copies([{"source": "a", "uid": uid, "harness": "cc", "records": bad_a}, {"source": "b", "uid": uid, "harness": "cc", "records": bad_b}])["status"] == "conflict"
