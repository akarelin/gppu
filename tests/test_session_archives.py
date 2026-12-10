"""Tests for `gppu.sessions.archives` (candidate classification, zero-extraction inspection, selective staging)."""

from __future__ import annotations

import json
import tarfile
import zipfile
from pathlib import Path

from gppu.sessions.archives import (
    backfill_archive_to_d26,
    classify_archive_member,
    inspect_session_archive,
    is_probable_llm_archive_uri,
    parse_hermes_session_json,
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


def test_backfill_archive_uses_ld_041_active_status_and_read_only_guard(tmp_path: Path, monkeypatch) -> None:
    """Offline test (no live DB) verifying archive backfill writes status='active', data.state='completed', and guards with READ_ONLY (23)."""
    import psycopg2.extras
    from gppu.core import READ_ONLY

    cc_uid = "22222222-3333-4444-8555-666666666666"
    cc_line = json.dumps({"type": "user", "sessionId": cc_uid, "uuid": "m1", "timestamp": "2026-12-06T10:00:00Z", "message": {"role": "user", "content": "hi"}}) + "\n"
    zpath = tmp_path / "prsvtr_20261206_ld041.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(f"alex-pc/.claude/projects/D--Dev-RAN/{cc_uid}.jsonl", cc_line)

    executed: list[tuple[str, tuple]] = []
    ev_calls: list[tuple[str, list]] = []

    class _FakeCursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, sql, params=()): executed.append((sql, tuple(params)))
        def fetchall(self): return []

    class _FakeConn:
        def cursor(self): return _FakeCursor()

    def _fake_execute_values(cur, sql, argslist, **kwargs):
        ev_calls.append((sql, list(argslist)))

    monkeypatch.setattr(psycopg2.extras, "execute_values", _fake_execute_values)

    res = backfill_archive_to_d26(
        zpath,
        "postgresql://unused",
        dry_run=False,
        locations={},
        stage_root=tmp_path / "stage",
        pg_conn=_FakeConn(),
    )
    assert res["sessions_inserted"] == 1
    assert len(ev_calls) >= 1
    sess_sql, sess_rows = ev_calls[0]
    assert f"& {int(READ_ONLY)}" in sess_sql
    assert sess_rows[0][3] == "active"
    assert json.loads(sess_rows[0][7])["state"] == "completed"
    # Message count refresh also guards on full READ_ONLY (23), not just Flags.RO (1)
    assert any(params and params[-1] == int(READ_ONLY) for _, params in executed)


def test_parse_hermes_session_json_and_rollback_isolated_d26_backfill(tmp_path: Path) -> None:
    import uuid
    import psycopg2
    from gppu import Env, glob

    cc_uid = str(uuid.uuid4())
    cx_uid = str(uuid.uuid4())
    web_uid = str(uuid.uuid4())
    hermes_uid = f"session_20261206_120000_{uuid.uuid4().hex[:8]}"

    cc_jsonl = "\n".join([
        json.dumps({"type": "user", "sessionId": cc_uid, "uuid": "u1", "timestamp": "2026-12-06T10:00:00Z", "cwd": "D:/Dev/RAN", "message": {"role": "user", "content": "Archive CC prompt"}}),
        json.dumps({"type": "assistant", "sessionId": cc_uid, "uuid": "u2", "timestamp": "2026-12-06T10:01:00Z", "message": {"role": "assistant", "model": "claude-opus-4-6", "content": [{"type": "text", "text": "Archive CC reply"}]}}),
    ]) + "\n"
    cx_jsonl = "\n".join([
        json.dumps({"type": "session_meta", "timestamp": "2026-12-06T11:00:00Z", "payload": {"id": cx_uid, "cwd": "D:/Dev/CRAP"}}),
        json.dumps({"type": "response_item", "timestamp": "2026-12-06T11:01:00Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Archive Codex prompt"}]}}),
    ]) + "\n"
    claude_web = json.dumps([
        {
            "uuid": web_uid,
            "name": "Archive Web Claude Chat",
            "created_at": "2026-12-06T12:00:00Z",
            "updated_at": "2026-12-06T12:05:00Z",
            "chat_messages": [
                {"sender": "human", "text": "Hello from export zip", "created_at": "2026-12-06T12:00:01Z"},
                {"sender": "assistant", "text": "Hi Alex from export", "created_at": "2026-12-06T12:01:00Z"},
            ],
        }
    ])
    hermes_obj = {
        "session_id": hermes_uid,
        "model": "claude-opus-4-6",
        "session_start": "2026-12-06T13:00:00Z",
        "last_updated": "2026-12-06T13:02:00Z",
        "messages": [
            {"role": "user", "content": "Hermes archive question", "timestamp": "2026-12-06T13:00:05Z"},
            {"role": "assistant", "content": "Hermes archive answer", "timestamp": "2026-12-06T13:01:00Z"},
        ],
    }
    hermes_file = tmp_path / f"{hermes_uid}.json"
    hermes_file.write_text(json.dumps(hermes_obj), encoding="utf-8")
    parsed_h = parse_hermes_session_json(hermes_file)
    assert parsed_h is not None
    assert parsed_h["harness"] == "hermes"
    assert parsed_h["uid"] == hermes_uid
    assert len(parsed_h["messages"]) == 2

    zpath = tmp_path / "prsvtr_20261206_unit_test.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(f"alex-pc/.claude/projects/D--Dev-RAN/{cc_uid}.jsonl", cc_jsonl)
        zf.writestr(f"alex-pc/.codex/sessions/2026/12/06/rollout-2026-12-06-{cx_uid}.jsonl", cx_jsonl)
        zf.writestr("exports/claude/conversations.json", claude_web)
        zf.writestr(f"alex-mac/.hermes/sessions/{hermes_uid}.json", json.dumps(hermes_obj))

    Env.reset()
    d26_url = glob("connections/postgres/pg/databases/d26/uri")
    if not d26_url:
        import pytest
        pytest.skip("d26 Postgres URI not configured in current environment")
    d26_url = str(d26_url)
    con = psycopg2.connect(d26_url)
    try:
        # 1. Dry-run writes nothing
        dry = backfill_archive_to_d26(
            zpath,
            d26_url,
            dry_run=True,
            locations={},
            stage_root=tmp_path / "stage",
            pg_conn=con,
        )
        assert dry["dry_run"] is True
        assert dry["members_selected"] == 4
        assert dry["sessions_inserted"] == 0

        # 2. Live execution inside rollback-isolated transaction
        res1 = backfill_archive_to_d26(
            zpath,
            d26_url,
            dry_run=False,
            locations={},
            stage_root=tmp_path / "stage",
            pg_conn=con,
        )
        assert res1["errors"] == []
        assert res1["members_extracted"] == 4
        assert res1["sessions_inserted"] == 4
        assert res1["messages_inserted"] >= 7
        assert set(res1["by_harness"].keys()) == {"cc", "cx", "claude_ai", "hermes"}

        with con.cursor() as cur:
            cur.execute(
                """
                SELECT meta->>'harness', meta->>'uid', (data->>'stored_messages')::int, meta->'files'
                FROM ONLY sessions.sessions
                WHERE meta->>'uid' = ANY(%s)
                """,
                ([cc_uid, cx_uid, web_uid, hermes_uid],),
            )
            rows = cur.fetchall()
            assert len(rows) == 4
            for h, u, stored_cnt, files_meta in rows:
                assert stored_cnt >= 1
                assert any("!" in k and v.get("source") == "archive_backfill" for k, v in files_meta.items())

        # 3. Second run in same transaction is 100% idempotent no-op
        res2 = backfill_archive_to_d26(
            zpath,
            d26_url,
            dry_run=False,
            locations={},
            stage_root=tmp_path / "stage",
            pg_conn=con,
        )
        assert res2["members_selected"] == 0
        assert res2["members_skipped_existing"] == 4
        assert res2["sessions_inserted"] == 0
        assert res2["messages_inserted"] == 0
    finally:
        con.rollback()
        con.close()
