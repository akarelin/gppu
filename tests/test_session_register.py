"""Unit tests for local-first synced_locations resolution & metadata-only session UID registration."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from gppu.sessions.archives import _build_archive_prefix_map, resolve_archive_uri_to_local_path
from gppu.sessions.register import (
    collect_archive_uid_copies,
    collect_genspark_copies,
    collect_local_root_copies,
    collect_manus_copies,
    collect_monica_copies,
    resolve_canonical_uri,
    resolve_local_copy_for_uri,
)


def test_resolve_canonical_uri_uses_dynamic_synced_rules() -> None:
    rules = [
        ("file://alex-pc/D:/OneDrive - Karelin/Tech", "m365://karelin/sharepoint/teams/Alex/files/Tech"),
        ("file://alex-pc/D:/OneDrive - Karelin", "m365://karelin/sharepoint/personal/alex_karelin_com/files/Documents"),
        ("file://alex-pc/D:/Downloads", "smb://s1.karel.in/Downloads"),
        ("file://alex-pc/D:/SD.agents", "smb://s1.karel.in/SD.agents"),
    ]
    # Deepest OneDrive synced subfolder wins over parent OneDrive root
    assert (
        resolve_canonical_uri(
            "D:/OneDrive - Karelin/Tech/exports/chatgpt.zip",
            synced_rules=rules,
            this_host="alex-pc",
        )
        == "m365://karelin/sharepoint/teams/Alex/files/Tech/exports/chatgpt.zip"
    )
    # Synology Drive synced folders tie to canonical smb://s1.karel.in/...
    assert (
        resolve_canonical_uri(
            r"D:\Downloads\export-2026.zip",
            synced_rules=rules,
            this_host="alex-pc",
        )
        == "smb://s1.karel.in/Downloads/export-2026.zip"
    )
    assert (
        resolve_canonical_uri(
            "file://alex-pc/D:/SD.agents/dotCodex/sessions/2026/12/12/rollout-abc.jsonl.zst",
            synced_rules=rules,
            this_host="alex-pc",
        )
        == "smb://s1.karel.in/SD.agents/dotCodex/sessions/2026/12/12/rollout-abc.jsonl.zst"
    )
    # Unsynced local path remains file://<host>/...
    assert (
        resolve_canonical_uri(
            "file://alex-pc/C:/Users/Alex/.claude/projects/p1/s1.jsonl",
            synced_rules=rules,
            this_host="alex-pc",
        )
        == "file://alex-pc/C:/Users/Alex/.claude/projects/p1/s1.jsonl"
    )


def test_resolve_local_copy_for_uri_local_first_and_no_smb_by_default(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "Downloads"
    downloads_dir.mkdir()
    export_zip = downloads_dir / "chatgpt.zip"
    export_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    local_uri = f"file://alex-pc/{downloads_dir.as_posix()}"
    rules = [(local_uri, "smb://s1.karel.in/Downloads")]

    # On alex-pc: resolves canonical server URI -> local hydrated file
    resolved = resolve_local_copy_for_uri(
        "smb://s1.karel.in/Downloads/chatgpt.zip",
        synced_rules=rules,
        this_host="alex-pc",
        allow_smb_mounts=False,
    )
    assert resolved is not None
    assert resolved.resolve() == export_zip.resolve()

    # On trix (different host, no local synced copy, allow_smb_mounts=False): returns None (never walks SMB!)
    resolved_trix = resolve_local_copy_for_uri(
        "smb://s1.karel.in/Downloads/chatgpt.zip",
        synced_rules=rules,
        this_host="trix",
        allow_smb_mounts=False,
    )
    assert resolved_trix is None


def test_build_archive_prefix_map_prefers_local_synced_copy_over_smb(tmp_path: Path) -> None:
    local_dl = tmp_path / "LocalDownloads"
    local_dl.mkdir()
    f = local_dl / "batch.zip"
    f.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    rules = [(f"file://alex-pc/{local_dl.as_posix()}", "smb://s1.karel.in/Downloads")]
    pmap = _build_archive_prefix_map(
        locations={},
        synced_rules=rules,
        this_host="alex-pc",
        allow_smb_mounts=False,
    )
    hit = resolve_archive_uri_to_local_path("smb://s1.karel.in/Downloads/batch.zip", pmap, this_host="alex-pc")
    assert hit is not None
    assert hit.resolve() == f.resolve()


def test_collect_archive_and_local_root_tie_to_canonical_server_uri(tmp_path: Path) -> None:
    dl = tmp_path / "Downloads"
    dl.mkdir()
    zpath = dl / "chatgpt-export.zip"
    payload = [
        {
            "id": "conv-sync-test-1",
            "title": "Synced Export Session",
            "create_time": 1765550000.0,
            "update_time": 1765550120.0,
            "current_node": "n2",
            "mapping": {
                "n1": {
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 1765550000.0,
                        "content": {"parts": ["hello"]},
                    }
                },
                "n2": {
                    "message": {
                        "author": {"role": "assistant"},
                        "create_time": 1765550120.0,
                        "content": {"parts": ["world"]},
                    }
                },
            },
        }
    ]
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("conversations.json", json.dumps(payload))

    import socket

    here = socket.gethostname().split(".")[0].casefold()
    rules = [(f"file://{here}/{dl.as_posix()}", "smb://s1.karel.in/Downloads")]

    obs, stats = collect_archive_uid_copies(zpath, synced_rules=rules)
    assert len(obs) == 1
    assert stats["archive_uri"] == "smb://s1.karel.in/Downloads/chatgpt-export.zip"
    assert obs[0]["archive_uri"] == "smb://s1.karel.in/Downloads/chatgpt-export.zip"
    assert obs[0]["copy_key"] == "smb://s1.karel.in/Downloads/chatgpt-export.zip!conversations.json"

    # Also test loose conversations.json in synced root
    loose = dl / "20261212-conversations.json"
    loose.write_text(json.dumps(payload), encoding="utf-8")
    root_obs, _ = collect_local_root_copies(dl, synced_rules=rules)
    assert len(root_obs) == 1
    assert root_obs[0]["copy_key"] == "smb://s1.karel.in/Downloads/20261212-conversations.json"


def test_collect_manus_genspark_monica_oneoffs(tmp_path: Path) -> None:
    # Manus folder + zip
    m_dir = tmp_path / "Manus" / "2025-04-08_test-task"
    m_dir.mkdir(parents=True)
    (m_dir / "conversation.md").write_text(
        "---\ntask_id: TaskABC123\ntitle: \"Manus Test\"\ncreated_at: 2025-04-08 10:00:00\nupdated_at: 2025-04-08 10:15:00\n---\n\n### User\nHi\n\n### Assistant\nHello\n",
        encoding="utf-8",
    )
    m_obs = collect_manus_copies([tmp_path / "Manus"], synced_rules=[])
    assert len(m_obs) == 1
    assert m_obs[0]["harness"] == "manus"
    assert m_obs[0]["uid"] == "TaskABC123"
    assert m_obs[0]["turns"] == 2

    # GenSpark json + html
    gs_dir = tmp_path / "GenSpark"
    gs_dir.mkdir()
    (gs_dir / "genspark_full_20250815.json").write_text(
        json.dumps({
            "conversations": [{
                "id": "1815d190-2a2b-4039-83d1-6dd1f751bf88",
                "title": "GS Backup",
                "created_at": "2025-08-14T23:36:00Z",
                "messages": [{"role": "user", "content": "hi", "timestamp": "2025-08-14T23:36:00Z"}],
            }]
        }),
        encoding="utf-8",
    )
    (gs_dir / "Genspark - Test.html").write_text(
        "<title>Genspark - Test</title><a href='https://www.genspark.ai/agents?id=1815d190-2a2b-4039-83d1-6dd1f751bf88'>x</a>",
        encoding="utf-8",
    )
    gs_obs = collect_genspark_copies([gs_dir], synced_rules=[])
    assert len(gs_obs) == 2
    assert {o["harness"] for o in gs_obs} == {"genspark"}
    assert {o["uid"] for o in gs_obs} == {"1815d190-2a2b-4039-83d1-6dd1f751bf88"}

    # Monica frontmatter md
    mon_dir = tmp_path / "ButterflyEffect.md"
    mon_dir.mkdir()
    (mon_dir / "2025-06-13_test.md").write_text(
        "---\ntitle: \"Monica Chat\"\ndate: \"2025-06-13\"\nurl: \"https://monica.im/home/chat/Monica?convId=conv%3Acd2ba209-127d-474b-8bd2-e46aaa94e3c0\"\nconversation_id: \"conv:cd2ba209-127d-474b-8bd2-e46aaa94e3c0\"\n---\nBody\n",
        encoding="utf-8",
    )
    mon_obs = collect_monica_copies([mon_dir], synced_rules=[])
    assert len(mon_obs) == 1
    assert mon_obs[0]["harness"] == "monica"
    assert mon_obs[0]["uid"] == "cd2ba209-127d-474b-8bd2-e46aaa94e3c0"


def test_register_session_copies_does_not_stretch_span_with_greatest_and_clamps_from_messages() -> None:
    import inspect
    from gppu.sessions.register import register_session_copies_to_d26

    src = inspect.getsource(register_session_copies_to_d26)
    assert "greatest(upper(sessions.sessions.span)" not in src
    assert "span = coalesce(sessions.sessions.span, EXCLUDED.span)" in src
    assert "FROM ONLY sessions.messages" in src
    assert "min(ts) AS m_lo" in src
    assert "max(ts) AS m_hi" in src


def test_retired_session_invariants_in_registry_register_archives_and_manager() -> None:
    import inspect
    import pytest
    from gppu import Flags
    from gppu.sessions import archives, manager, register, registry

    # 1. Helper & reconstruct_session preserve '[Retired ' title and enforce archived + flag 16 + state='archived'.
    assert registry.is_retired_session_title("[Retired 261226] Architect")
    assert registry.is_retired_session_title(" [retired 261225] LD Dev")
    assert not registry.is_retired_session_title("LD Dev")

    data = {"title": "[Retired 261226] Architect", "state": "active", "live_streaming": True}
    meta = {"display_name": "[Retired 261226] Architect"}
    st, fl = registry.enforce_retired_session_fields("active", 0, data, meta)
    assert st == "archived"
    assert fl == int(Flags.ARCHIVED)
    assert data["state"] == "archived"
    assert data["live_streaming"] is False

    rec = registry.reconstruct_session(
        "uid-arch",
        {
            "kind": "agy",
            "data": {"title": "[Retired 261225] Architect"},
            "meta": {"display_name": "[Retired 261225] Architect", "named": "[Retired 261225] Architect"},
            "span_start": None,
            "span_end": None,
        },
        [{"source": "sd_agents", "harness": "agy", "title": "Architect"}],
    )
    assert rec["meta"]["display_name"] == "[Retired 261225] Architect"
    assert rec["data"]["title"] == "[Retired 261225] Architect"

    # 2. Both register_session_copies_to_d26 and archive backfill use retired conflict preservation SQL.
    for fn in (register.register_session_copies_to_d26, archives.backfill_archive_to_d26):
        src = inspect.getsource(fn)
        assert "enforce_retired_session_fields" in src
        assert "CONFLICT_FLAGS_SQL" in src

    # 3. manager.set_session_archived refuses unarchiving a '[Retired ' session.
    class _FakeCur:
        description = [("id",), ("title",), ("data_title",), ("meta_display_name",), ("status",), ("prev_status",)]

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        def execute(self, _sql, _params=()):
            pass

        def fetchone(self):
            return (
                "20010101-a2af-8333-8000-000000000001",
                "[Retired 261226] IoT Dev",
                "[Retired 261226] IoT Dev",
                "[Retired 261226] IoT Dev",
                "archived",
                "active",
            )

    class _FakeCon:
        def cursor(self):
            return _FakeCur()

    with pytest.raises(ValueError, match="retired"):
        manager.archive_session(_FakeCon(), "20010101-a2af-8333-8000-000000000001", archived=False)
