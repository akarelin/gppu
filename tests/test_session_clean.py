"""Focused unit tests for `gppu.sessions.clean` offline session cleaner engine."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from gppu.sessions import CleanConfig, SessionCleaner, clean


def _jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _cc(uid: str, text: str, **extra) -> dict:
    return {
        "type": "user",
        "sessionId": uid,
        "uuid": extra.pop("uuid", "u1"),
        "timestamp": extra.pop("timestamp", "2026-08-20T02:00:00Z"),
        "message": {"role": "user", "content": text},
        **extra,
    }


def _cleaner(tmp_path: Path) -> SessionCleaner:
    cfg = CleanConfig.defaults(home=tmp_path, sd_agents_root=tmp_path / "sd_agents")
    cfg.cache_path = tmp_path / "cache.sqlite"
    return SessionCleaner(cfg)


def test_clean_module_has_zero_api_or_db_dependencies() -> None:
    src = Path(clean.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.add(node.module.split(".")[0])
    forbidden = {"httpx", "psycopg", "psycopg2", "fastapi", "sqlalchemy", "manager", "archives"}
    assert imported.isdisjoint(forbidden), f"unexpected API/DB imports in gppu.sessions.clean: {imported & forbidden}"


def test_session_cleaner_offline_scan_classify_merge_combine_and_move(tmp_path: Path) -> None:
    cleaner = _cleaner(tmp_path)
    uid_dup = "11111111-1111-4111-8111-111111111111"
    uid_junk = "22222222-2222-4222-8222-222222222222"
    uid_join = "33333333-3333-4333-8333-333333333333"

    r1 = _cc(uid_dup, "First turn", uuid="u1")
    r2 = _cc(uid_dup, "Second turn", uuid="u2", timestamp="2026-08-20T02:05:00Z")
    p_short = _jsonl(cleaner.CLAUDE_ROOT / "D--Dev" / f"{uid_dup}.jsonl", [r1])
    p_long = _jsonl(cleaner.CLAUDE_ROOT / "D--Dev" / f"{uid_dup} (1).jsonl", [r1, r2])
    p_junk = _jsonl(cleaner.CLAUDE_ROOT / "D--Dev" / f"{uid_junk}.jsonl", [_cc(uid_junk, "/exit", uuid="u3")])
    p_join = _jsonl(cleaner.CLAUDE_ROOT / "D--Dev" / f"{uid_join}.jsonl", [_cc(uid_join, "Continued", uuid="u4", timestamp="2026-08-20T02:10:00Z")])

    groups = cleaner.collect_sessions(scope="local", use_cache=True)
    assert cleaner.CACHE_PATH.is_file()

    # Duplicate promotion merges longer sync copy into clean `<uid>.jsonl`
    dups = cleaner.find_duplicates(groups)
    assert len(dups) == 1 and dups[0]["status"] == "ready"
    cleaner.merge_duplicate_group(dups[0], dry_run=False)
    assert p_short.exists() and not p_long.exists()
    _, _, turns, _ = cleaner.scan(p_short)
    assert turns == 2

    # Non-human cleanup moves junk to DEST_ROOT
    groups2 = cleaner.collect_sessions(scope="local", use_cache=True)
    g_junk = cleaner.find_session_by_uid(groups2, uid_junk)[0]
    assert cleaner.classify_group(g_junk, keep=0)[0] == "non-human"
    cleaner.move_group(g_junk, dry_run=False)
    assert not p_junk.exists()
    assert list(cleaner.DEST_ROOT.rglob(f"{uid_junk}.jsonl"))

    # Combine merges distinct same-harness session and archives source to MERGED_ROOT
    g_dup = cleaner.find_session_by_uid(groups2, uid_dup)[0]
    g_join = cleaner.find_session_by_uid(groups2, uid_join)[0]
    combined = cleaner.combine_sessions(g_dup, [g_join], dry_run=False)
    assert combined["lines_after"] == 3 and not p_join.exists()
    assert list(cleaner.MERGED_ROOT.rglob(f"{uid_join}.jsonl"))

    # Move session to another Claude project folder
    groups3 = cleaner.collect_sessions(scope="local", use_cache=False)
    g_moved = cleaner.find_session_by_uid(groups3, uid_dup)[0]
    cleaner.move_session(g_moved, "D--Other", dry_run=False)
    assert not p_short.exists()
    assert (cleaner.CLAUDE_ROOT / "D--Other" / f"{uid_dup}.jsonl").is_file()


def test_session_cleaner_conflict_refuses_auto_merge_and_stitches(tmp_path: Path) -> None:
    cleaner = _cleaner(tmp_path)
    uid = "44444444-4444-4444-8444-444444444444"
    r1 = _cc(uid, "Start", uuid="u1")
    p_a = _jsonl(cleaner.CLAUDE_ROOT / "ProjA" / f"{uid}.jsonl", [r1, _cc(uid, "Branch A", uuid="u2a")])
    p_b = _jsonl(cleaner.CLAUDE_ROOT / "ProjB" / f"{uid}.jsonl", [r1, _cc(uid, "Branch B", uuid="u2b", timestamp="2026-08-20T02:06:00Z")])

    dups = cleaner.find_duplicates(cleaner.collect_sessions(scope="local", use_cache=False))
    assert len(dups) == 1 and dups[0]["status"] == "conflict"
    with pytest.raises(ValueError, match="conflict"):
        cleaner.merge_duplicate_group(dups[0], dry_run=False)

    cleaner.merge_duplicate_group(dups[0], dry_run=False, resolution="stitch", keep_path=p_a)
    assert p_a.exists() and not p_b.exists()
    _, _, turns, _ = cleaner.scan(p_a)
    assert turns == 3
