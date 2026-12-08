"""Tests for `gppu.session_archives` (candidate classification, zero-extraction inspection, selective staging)."""

from __future__ import annotations

import json
import tarfile
import zipfile
from pathlib import Path

from gppu.session_archives import (
    classify_archive_member,
    inspect_session_archive,
    is_probable_llm_archive_uri,
    staged_archive_members,
)


def test_archive_uri_and_member_classification() -> None:
    assert is_probable_llm_archive_uri(r"D:\[RELOG]\pres\prsvtr_20260723_105030_from-pc.rar")
    assert is_probable_llm_archive_uri(r"D:\[RELOG]\pres\preserved.by_host.tar.gz")
    assert is_probable_llm_archive_uri(r"D:\[RELOG]\LLMs\Claude\280809 data-ac8fb684-85fc-4f98-af46-f7f72d2470ae-1786320351-batch-0000.zip")
    assert is_probable_llm_archive_uri(r"D:\[RELOG]\LLMs\ChatGPT\260724 a60608bb38ceb475551dff9ce52432d8c1b885fea57ee517ab7f1f534ff10778-2026-07-24-10-16-50-cb3a356901d74a53ac7bdbba1887c043.zip")
    assert is_probable_llm_archive_uri(r"D:\[RELOG]\LLMs.sessions\__ALLSESSIONS\llms\jsonl.rar")
    assert is_probable_llm_archive_uri("smb://s1.karel.in/SD.Lake/AlexLake/{Spaces} moved from/250328 #AI #DataPreservation - Backup of OpenAI and Claude/a60608bb38ceb475551dff9ce52432d8c1b885fea57ee517ab7f1f534ff10778-2025-03-28-05-05-39-776389e499e64a2da2306b870a8c6186.zip")

    # Noise archives must be rejected cleanly
    assert not is_probable_llm_archive_uri(r"D:\Dev\RAN\AI\hermes\hermes-teams-app.zip")
    assert not is_probable_llm_archive_uri(r"D:\[RELOG]\pres\cromium_profiles.tar.gz")
    assert not is_probable_llm_archive_uri(r"D:\SD.agents\skills.tar.gz")
    assert not is_probable_llm_archive_uri("smb://s1.karel.in/SD.tools/Software/KeePass 2.58.rar")

    # Member classification
    assert classify_archive_member("alex-pc/llms/.claude/projects/D--Dev-RAN/08a997db-6497-49ff-a16b-d36d68122ff0.jsonl") == (
        "jsonl",
        "cc",
        "08a997db-6497-49ff-a16b-d36d68122ff0",
    )
    assert classify_archive_member("alex-pc/.codex/sessions/2026/12/01/rollout-2026-12-01T10-00-00-a7fea8ca-2257-4e2b-84c4-217f5a75b2ae.jsonl") == (
        "jsonl",
        "cx",
        "a7fea8ca-2257-4e2b-84c4-217f5a75b2ae",
    )
    assert classify_archive_member("conversations.json", archive_name="data-ac8fb684-85fc-4f98-af46-f7f72d2470ae.zip") == (
        "export_json",
        "claude_ai",
        None,
    )
    assert classify_archive_member(".hermes/sessions/session_20261201_120000_abcd.json") == (
        "hermes_json",
        "hermes",
        "session_20261201_120000_abcd",
    )
    assert classify_archive_member("alex-pc/.claude/settings.json") is None
    assert classify_archive_member("alex-pc/.claude/history.jsonl") is None
    assert classify_archive_member("node_modules/pkg/data.jsonl") is None


def test_inspect_and_selective_stage_zip_and_tar_gz(tmp_path: Path) -> None:
    cc_uid = "11111111-2222-4333-8444-555555555555"
    cx_uid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    cc_line = json.dumps({"type": "user", "sessionId": cc_uid, "timestamp": "2026-12-05T10:00:00Z", "message": {"role": "user", "content": "hello"}}) + "\n"
    cx_line = json.dumps({"type": "session_meta", "timestamp": "2026-12-06T10:00:00Z", "payload": {"id": cx_uid, "cwd": "D:/Dev/RAN"}}) + "\n"

    # 1. ZIP archive
    zpath = tmp_path / "prsvtr_20261206_test.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(f"alex-pc/.claude/projects/D--Dev-RAN/{cc_uid}.jsonl", cc_line)
        zf.writestr(f"alex-pc/.codex/sessions/2026/12/06/rollout-2026-12-06-{cx_uid}.jsonl", cx_line)
        zf.writestr("alex-pc/.claude/settings.json", "{}")
        zf.writestr("unrelated/big.bin", b"x" * 128)

    rep = inspect_session_archive(zpath, existing_uids={cc_uid})
    assert rep.indexed is True
    assert rep.classification == "preservator_backup"
    assert len(rep.session_members) == 2
    assert rep.unique_uid_hints == 2
    assert rep.already_in_d26 == 1
    assert rep.missing_from_d26 == 1

    wanted = [m.member_path for m in rep.session_members]
    with staged_archive_members(zpath, wanted, stage_root=tmp_path / "stage") as staged:
        assert len(staged) == 2
        for mp, fp in staged.items():
            assert fp.is_file() and fp.stat().st_size > 0
            assert "unrelated" not in mp
        stage_dir = next(iter(staged.values())).parents[4]
    assert not stage_dir.exists()  # cleaned up automatically

    # 2. TAR.GZ archive
    tpath = tmp_path / "chatgpt_export_test.tar.gz"
    conv_bytes = json.dumps([{"id": "c1", "title": "Test", "mapping": {}}]).encode("utf-8")
    with tarfile.open(tpath, "w:gz") as tf:
        src_conv = tmp_path / "conversations.json"
        src_conv.write_bytes(conv_bytes)
        tf.add(src_conv, arcname="export/conversations.json")
        src_other = tmp_path / "user.json"
        src_other.write_text("{}", encoding="utf-8")
        tf.add(src_other, arcname="export/user.json")

    trep = inspect_session_archive(tpath)
    assert trep.indexed is True
    assert trep.classification == "chatgpt_export"
    assert len(trep.session_members) == 1
    assert trep.session_members[0].member_kind == "export_json"

    with staged_archive_members(tpath, [trep.session_members[0].member_path], stage_root=tmp_path / "stage") as staged:
        assert list(staged.keys()) == ["export/conversations.json"]
        assert json.loads(staged["export/conversations.json"].read_text(encoding="utf-8"))[0]["id"] == "c1"
