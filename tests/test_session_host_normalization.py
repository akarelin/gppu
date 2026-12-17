"""Regression tests for canonical session host normalization and primary compute host resolution."""

from __future__ import annotations

from datetime import UTC, datetime

from gppu.sessions.registry import (
    host_from_path,
    normalize_host,
    reconstruct_session,
    resolve_session_host,
)


def test_normalize_host_canonicalizes_case_domains_wsl_and_rejects_sentinels() -> None:
    assert normalize_host("Alex-PC") == "alex-pc"
    assert normalize_host("alex-pc") == "alex-pc"
    assert normalize_host("Alex-PC.karel.in") == "alex-pc"
    assert normalize_host("Alex-Mac.local") == "alex-mac"
    assert normalize_host("s1.karel.in") == "s1"
    assert normalize_host("s1.karel.in.") == "s1"
    assert normalize_host("TRIX.karel.in") == "trix"
    assert normalize_host("Alex-PC.WSL") == "alex-pc.wsl"
    assert normalize_host("OpenAI") == "openai"
    assert normalize_host("Claude") == "claude"

    for bad in (None, "", "   ", "?", "-", "--", "unknown", "UNKNOWN", "none", "null", "n/a", "localhost", "127.0.0.1", "codex", "claude-code"):
        assert normalize_host(bad) is None, f"expected None for {bad!r}"


def test_host_from_path_rejects_harness_names_in_dated_folders() -> None:
    assert host_from_path(r"D:\[RELOG]\LLMs\Codex\260728 codex\2026\07\26\rollout.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/260716 claude/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/260720 openclaw/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/260720 hermes/foo.jsonl") is None
    assert host_from_path("/mnt/S1/Archive/260729 iot/foo.jsonl") == "iot"
    assert host_from_path("/mnt/S1/Archive/Codex-alex-pc/foo.jsonl") == "alex-pc"


def test_reconstruct_session_normalizes_hosts_and_filters_archive_storage_hosts() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    # Mixed case + NAS archive host must resolve cleanly to canonical compute host `alex-pc`
    rec = reconstruct_session(
        "s-arch-1",
        {
            "kind": "agy",
            "data": {"host": "Alex-PC", "cwd": "D:/Dev/CRAP"},
            "meta": {"hosts": ["Alex-PC", "s1.karel.in", "?"]},
        },
        [
            {"source": "fs", "source_id": "smb://s1.karel.in/Lake/s-arch-1.jsonl", "host": "s1.karel.in"},
            {"source": "live_session_watcher", "source_id": "c:/logs/s-arch-1.jsonl", "host": "alex-pc"},
        ],
        now=now,
    )
    assert rec["data"]["host"] == "alex-pc"
    assert rec["meta"]["hosts"] == ["alex-pc", "s1"]

    # Recover compute host when existing row only had archive host `s1.karel.in`
    rec_recover = reconstruct_session(
        "s-arch-2",
        {
            "kind": "agy",
            "data": {"host": "s1.karel.in"},
            "meta": {"hosts": ["s1.karel.in"]},
        },
        [
            {"source": "live_session_watcher", "source_id": "/home/alex/t.jsonl", "host": "trix.karel.in"},
        ],
        now=now,
    )
    assert rec_recover["data"]["host"] == "trix"
    assert rec_recover["meta"]["hosts"] == ["s1", "trix"]

    # Archive-only observations collapse `s1` and `s1.karel.in` into canonical `s1`
    rec_s1 = reconstruct_session(
        "s-arch-3",
        None,
        [
            {"source": "fs", "source_id": "a", "host": "s1"},
            {"source": "fs", "source_id": "b", "host": "s1.karel.in"},
        ],
        now=now,
    )
    assert rec_s1["data"]["host"] == "s1"
    assert rec_s1["meta"]["hosts"] == ["s1"]

    # Sentinel-only hosts are dropped cleanly from both `data.host` and `meta.hosts`
    rec_bad = reconstruct_session(
        "s-bad-1",
        {"data": {"host": "?"}, "meta": {"hosts": ["?", "unknown", "-"]}},
        [{"source": "fs", "source_id": "x", "host": "codex"}],
        now=now,
    )
    assert "host" not in rec_bad["data"]
    assert "hosts" not in rec_bad["meta"]


def test_reconstruct_session_disambiguates_multi_compute_hosts_by_cwd_and_recency() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    # Windows path disambiguates Alex-PC vs alex-mac + archive s1
    win_rec = reconstruct_session(
        "s-cwd-win",
        None,
        [
            {"source": "timeline", "source_id": "t1", "host": "Alex-PC", "cwd": r"D:\Dev\CRAP"},
            {"source": "timeline", "source_id": "t2", "host": "alex-mac"},
            {"source": "fs", "source_id": "f1", "host": "s1.karel.in"},
        ],
        now=now,
    )
    assert win_rec["data"]["host"] == "alex-pc"
    assert win_rec["meta"]["hosts"] == ["alex-mac", "alex-pc", "s1"]

    # macOS path disambiguates Alex-Mac vs Alex-PC + s1
    mac_rec = reconstruct_session(
        "s-cwd-mac",
        None,
        [
            {"source": "timeline", "source_id": "t1", "host": "Alex-PC"},
            {"source": "timeline", "source_id": "t2", "host": "Alex-Mac", "cwd": "/Users/alex/Dev/CRAP"},
            {"source": "fs", "source_id": "f1", "host": "s1"},
        ],
        now=now,
    )
    assert mac_rec["data"]["host"] == "alex-mac"

    # Linux CWD slug disambiguates five vs Alex-PC + s1
    linux_rec = reconstruct_session(
        "s-cwd-linux",
        None,
        [
            {"source": "timeline", "source_id": "t1", "host": "Alex-PC", "cwd": "-home-alex-RAN"},
            {"source": "timeline", "source_id": "t2", "host": "five"},
            {"source": "fs", "source_id": "f1", "host": "s1"},
        ],
        now=now,
    )
    assert linux_rec["data"]["host"] == "five"

    # WSL vs native Windows on same machine disambiguated by POSIX vs Windows cwd
    assert resolve_session_host(["alex-pc", "alex-pc.wsl", "s1"], cwd="/home/alex/CRAP") == "alex-pc.wsl"
    assert resolve_session_host(["alex-pc", "alex-pc.wsl", "s1"], cwd=r"D:\Dev\CRAP") == "alex-pc"

    # Same-OS multi-host tie-break: live hook/watcher beats non-live fs/archive sync copy
    live_beats_fs = reconstruct_session(
        "s-live-win",
        None,
        [
            {"source": "live_session_watcher", "source_id": "l1", "host": "alex-pc", "cwd": r"D:\Dev\CRAP", "ended_at": "2026-12-15T10:00:00Z"},
            {"source": "fs", "source_id": "f1", "host": "alex-laptop", "ended_at": "2026-12-16T01:00:00Z"},
            {"source": "fs", "source_id": "f2", "host": "s1.karel.in"},
        ],
        now=now,
    )
    assert live_beats_fs["data"]["host"] == "alex-pc"

    # Same live tier: strictly latest active copy wins
    newer_live = reconstruct_session(
        "s-live-newer",
        None,
        [
            {"source": "live_session_watcher", "source_id": "l1", "host": "alex-pc", "cwd": r"D:\Dev\CRAP", "ended_at": "2026-12-15T10:00:00Z"},
            {"source": "live_session_watcher", "source_id": "l2", "host": "alex-laptop", "cwd": r"D:\Dev\CRAP", "ended_at": "2026-12-15T15:00:00Z"},
        ],
        now=now,
    )
    assert newer_live["data"]["host"] == "alex-laptop"

    # Genuinely ambiguous tie (no cwd, no timestamps, same non-live tier) stays unset
    ambig = reconstruct_session(
        "s-ambig",
        None,
        [
            {"source": "timeline", "source_id": "t1", "host": "Alex-PC"},
            {"source": "timeline", "source_id": "t2", "host": "alex-mac"},
        ],
        now=now,
    )
    assert "host" not in ambig["data"]
    assert ambig["meta"]["hosts"] == ["alex-mac", "alex-pc"]
