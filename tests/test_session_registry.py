from __future__ import annotations

from datetime import UTC, datetime

from gppu import SessionObservation, Shard, ShardUUID
from gppu.session_registry import (
    compare_transcript_copies,
    cwd_from_path,
    evidence_hash,
    host_from_path,
    normalize_harness,
    normalize_session_uid,
    reconstruct_session,
    valid_session_time,
)


def test_session_observation_core_class_and_shard():
    oid = ShardUUID.create(Shard.SESSIONS_INSTANCES)
    assert oid.shard == 0x200A
    obs = SessionObservation(
        id=oid,
        type="observation",
        kind="sd_agents",
        data={"relation": "canonical", "bytes": 1200},
        meta={
            "source": "sd_agents",
            "source_id": "dotClaude/projects/D--Dev/s1.jsonl",
            "session_uid": "s1",
            "evidence_hash": "sha256:abc",
            "display_name": "s1.jsonl",
        },
    )
    assert obs.source == "sd_agents"
    assert obs.source_id == "dotClaude/projects/D--Dev/s1.jsonl"
    assert obs.session_uid == "s1"
    assert obs.evidence_hash == "sha256:abc"
    assert obs.relation == "canonical"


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
