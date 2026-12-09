"""Offline local session transcript scanner, classifier, duplicate merger, and mover (`gppu.sessions.clean`).

Pure local filesystem engine with zero network, API, or database dependencies.
Shared by `RAN/Hosts/tui/sessions-clean.py`, `sessions_clean_tui.py`, and
`SessionManagerApp`'s offline Clean modal (`session_manager.py`).
"""

from __future__ import annotations

import filecmp
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .registry import (
    ParsedSessionFile,
    compare_transcript_copies,
    diff_transcript_copies,
    evidence_hash,
    merge_transcript_records,
    normalize_harness,
    parse_session_file,
    read_agy_summaries,
)

WINDOWS = os.name == "nt"
IGNORE_FILES = frozenset({"journal.jsonl", "history.jsonl"})
PARSER_VERSION = 2

HARNESS_TO_PROVIDER: dict[str, str] = {"cc": "claude", "cx": "codex", "agy": "agy"}
PROVIDER_TO_HARNESS: dict[str, str] = {"claude": "cc", "codex": "cx", "agy": "agy"}

# Session directories are named by session id; `memory` and other named
# folders under a project are not session state.
SESSION_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.I,
)


def default_cache_path(home: Path | None = None) -> Path:
    if WINDOWS:
        return Path(r"C:\.cache\sessions-clean\scan_cache.sqlite")
    return (home or Path.home()) / ".cache" / "sessions-clean" / "scan_cache.sqlite"


def _real(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path.absolute()))


def _provider(harness: str | None) -> str:
    return HARNESS_TO_PROVIDER.get(harness or "", harness or "unknown")


def _harness(provider: str | None) -> str | None:
    return PROVIDER_TO_HARNESS.get(provider or "", normalize_harness(provider))


@dataclass
class CleanConfig:
    """Resolved local paths and thresholds for offline session cleaning."""

    claude_root: Path
    codex_root: Path
    agy_root: Path
    agy_cli_root: Path
    sd_agents_root: Path
    archive_root: Path
    dest_root: Path
    orphan_root: Path
    damaged_root: Path
    merged_root: Path
    sd_roots: tuple[str, ...]
    cache_path: Path
    keep_hours: int = 24
    preview: int = 120
    show_kept: bool = False

    @classmethod
    def defaults(cls, home: Path | None = None, *, sd_agents_root: Path | None = None) -> CleanConfig:
        base = home or Path.home()
        sd = sd_agents_root or (base / "SD.agents")
        archive = sd / "claude.not"
        return cls(
            claude_root=base / ".claude" / "projects",
            codex_root=base / ".codex" / "sessions",
            agy_root=base / ".gemini" / "antigravity",
            agy_cli_root=base / ".gemini" / "antigravity-cli",
            sd_agents_root=sd,
            archive_root=archive,
            dest_root=archive / "_human",
            orphan_root=archive / "_session",
            damaged_root=archive / "_readable",
            merged_root=archive / "_merged",
            sd_roots=("dotClaude/projects", "dotCodex/sessions"),
            cache_path=default_cache_path(base),
        )

    @classmethod
    def from_env(cls) -> CleanConfig:
        from .. import detect_os, glob, glob_int, glob_list

        home = Path.home()
        platform = detect_os().value
        sd_agents_root = Path(glob("locations/sd-agents")[f"local/{platform}"])
        archive = sd_agents_root / glob("management/sessions/sessions_clean/archive")
        return cls(
            claude_root=home / glob("management/harness/harnesses/cc/sessions"),
            codex_root=home / glob("management/harness/harnesses/cx/sessions"),
            agy_root=home / glob("management/harness/harnesses/agy/sessions"),
            agy_cli_root=home / glob("management/harness/harnesses/agy/cli_sessions"),
            sd_agents_root=sd_agents_root,
            archive_root=archive,
            dest_root=archive / glob("management/sessions/sessions_clean/buckets/human"),
            orphan_root=archive / glob("management/sessions/sessions_clean/buckets/orphan"),
            damaged_root=archive / glob("management/sessions/sessions_clean/buckets/damaged"),
            merged_root=archive / glob("management/sessions/sessions_clean/buckets/merged"),
            sd_roots=tuple(glob_list("management/sessions/sessions_clean/sd_roots")),
            cache_path=default_cache_path(home),
            keep_hours=glob_int("management/sessions/sessions_clean/keep_hours"),
            preview=glob_int("management/sessions/sessions_clean/preview"),
            show_kept=bool(glob("management/sessions/sessions_clean/show_kept")),
        )


class ScanCache:
    """Stat-keyed SQLite cache of `parse_session_file` summaries in C:\\.cache / ~/.cache."""

    def __init__(self, path: Path | None = None, enabled: bool = True):
        self.path = path if path is not None else default_cache_path()
        self.enabled = enabled
        self._con: sqlite3.Connection | None = None
        self._dirty = 0

    def __enter__(self) -> ScanCache:
        if not self.enabled:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.path, timeout=30)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute(
            """
            CREATE TABLE IF NOT EXISTS parsed_files (
              resolved_path TEXT PRIMARY KEY,
              size INTEGER NOT NULL,
              mtime_ns INTEGER NOT NULL,
              parser_version INTEGER NOT NULL,
              payload_json TEXT NOT NULL
            )
            """
        )
        return self

    def __exit__(self, *_exc) -> None:
        if self._con is not None:
            if self._dirty:
                self._con.commit()
            self._con.close()
            self._con = None

    def _serialize(self, parsed: ParsedSessionFile | None, error: str | None) -> str:
        if error is not None:
            return json.dumps({"error": error}, ensure_ascii=False)
        assert parsed is not None
        return json.dumps(
            {
                "path": parsed.path,
                "harness": parsed.harness,
                "uid": parsed.uid,
                "raw_uid": parsed.raw_uid,
                "uid_alias": parsed.uid_alias,
                "parent_uid": parsed.parent_uid,
                "subagent": parsed.subagent,
                "sidechain_only": parsed.sidechain_only,
                "turns": parsed.turns,
                "human_messages": list(parsed.human_messages[:10]),
                "typed_topic": parsed.typed_topic,
                "ignored_prompts": list(parsed.ignored_prompts),
                "title": parsed.title,
                "topic": parsed.topic,
                "name": parsed.name,
                "display_name": parsed.display_name,
                "normalized_name": parsed.normalized_name,
                "cwd": parsed.cwd,
                "models": list(parsed.models),
                "span_start": parsed.span_start.isoformat() if parsed.span_start else None,
                "span_end": parsed.span_end.isoformat() if parsed.span_end else None,
                "line_count": parsed.line_count,
                "end_bytes": parsed.end_bytes,
                "file_size": parsed.file_size,
            },
            ensure_ascii=False,
        )

    def _deserialize(self, payload_json: str, path: Path) -> ParsedSessionFile:
        data = json.loads(payload_json)
        if "error" in data:
            raise ValueError(data["error"])
        span_start = datetime.fromisoformat(data["span_start"]) if data.get("span_start") else None
        span_end = datetime.fromisoformat(data["span_end"]) if data.get("span_end") else None
        times = tuple(t for t in (span_start, span_end) if t is not None)
        return ParsedSessionFile(
            path=str(path.absolute()),
            harness=data.get("harness"),
            uid=data.get("uid"),
            raw_uid=data.get("raw_uid"),
            uid_alias=data.get("uid_alias"),
            parent_uid=data.get("parent_uid"),
            subagent=bool(data.get("subagent")),
            sidechain_only=bool(data.get("sidechain_only")),
            turns=int(data.get("turns") or 0),
            human_messages=tuple(data.get("human_messages") or ()),
            typed_topic=str(data.get("typed_topic") or ""),
            ignored_prompts=tuple(data.get("ignored_prompts") or ()),
            title=data.get("title"),
            topic=data.get("topic"),
            name=data.get("name"),
            display_name=data.get("display_name"),
            normalized_name=str(data.get("normalized_name") or ""),
            cwd=data.get("cwd"),
            models=tuple(data.get("models") or ()),
            times=times,
            span_start=span_start,
            span_end=span_end,
            line_count=int(data.get("line_count") or 0),
            end_bytes=int(data.get("end_bytes") or 0),
            file_size=int(data.get("file_size") or 0),
        )

    def parse(self, path: Path) -> ParsedSessionFile:
        if self._con is None:
            return parse_session_file(path, strict=True)
        st = path.stat()
        key = _real(path)
        row = self._con.execute(
            "SELECT size, mtime_ns, parser_version, payload_json FROM parsed_files WHERE resolved_path = ?",
            (key,),
        ).fetchone()
        if row and row[0] == st.st_size and row[1] == st.st_mtime_ns and row[2] == PARSER_VERSION:
            return self._deserialize(row[3], path)
        try:
            parsed = parse_session_file(path, strict=True)
        except ValueError as err:
            self._con.execute(
                "INSERT OR REPLACE INTO parsed_files VALUES (?, ?, ?, ?, ?)",
                (key, st.st_size, st.st_mtime_ns, PARSER_VERSION, self._serialize(None, str(err))),
            )
            self._dirty += 1
            if self._dirty >= 50:
                self._con.commit()
                self._dirty = 0
            raise
        self._con.execute(
            "INSERT OR REPLACE INTO parsed_files VALUES (?, ?, ?, ?, ?)",
            (key, st.st_size, st.st_mtime_ns, PARSER_VERSION, self._serialize(parsed, None)),
        )
        self._dirty += 1
        if self._dirty >= 50:
            self._con.commit()
            self._dirty = 0
        return parsed

    def invalidate(self, paths: list[Path]) -> None:
        if not self.enabled or not self.path.exists():
            return
        keys = [(_real(p),) for p in paths]
        if not keys:
            return
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.executemany("DELETE FROM parsed_files WHERE resolved_path = ?", keys)
            con.commit()
        finally:
            con.close()


def typed_line(session: Any) -> str:
    """The first line a person typed in a session, '' when no one did."""
    if isinstance(session, ParsedSessionFile):
        return session.typed_topic
    _, dash, line = session.data["normalized_name"].partition(" - ")
    return line.removesuffix(f".{session.uid}.jsonl" if session.uid else ".jsonl") if dash else ""


def age_hours(files) -> float:
    """Hours since the newest mtime/ctime across `files`."""
    stamps = [max(p.stat().st_mtime, p.stat().st_ctime) for p in files if p.exists()]
    return (time.time() - max(stamps)) / 3600 if stamps else 0.0


def age(hours: float) -> str:
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.0f}d"


def scan(path: Path, *, cache: ScanCache | None = None):
    """Parse a session file using the shared `gppu.sessions.registry.parse_session_file` code path."""
    parsed = cache.parse(path) if cache is not None else parse_session_file(path, strict=True)
    human = [parsed.typed_topic] if parsed.typed_topic else []
    ignored = list(parsed.ignored_prompts)
    return human, ignored, parsed.turns, parsed


def _apply_parsed_metadata(g: dict[str, Any], parsed_list: list[ParsedSessionFile]) -> None:
    if not parsed_list:
        return
    human: list[str] = []
    ignored: list[str] = []
    turns = 0
    models: set[str] = set()
    starts: list[datetime] = []
    ends: list[datetime] = []
    title = None
    topic = ""
    cwd = None
    line_count = 0

    for p in parsed_list:
        if p.typed_topic and p.typed_topic not in human:
            human.append(p.typed_topic)
        for ig in p.ignored_prompts:
            if ig not in ignored:
                ignored.append(ig)
        turns = max(turns, p.turns)
        line_count = max(line_count, p.line_count)
        models.update(p.models)
        if p.span_start:
            starts.append(p.span_start)
        if p.span_end:
            ends.append(p.span_end)
        if p.title and not title:
            title = p.title
        if p.topic and len(p.topic) > len(topic):
            topic = p.topic
        if p.cwd and not cwd:
            cwd = p.cwd
        if p.sidechain_only:
            g["protect"] = "top-level transcript is sidechain/internal"

    g["human"] = human
    g["ignored"] = [] if human else ignored
    g["turns"] = turns
    g["lines"] = line_count
    g["models"] = sorted(models)
    g["title"] = title
    g["topic"] = topic or None
    g["cwd"] = cwd
    g["span_start"] = min(starts) if starts else None
    g["span_end"] = max(ends) if ends else None
    g["parsed"] = parsed_list


def claude_groups(
    root: Path,
    *,
    store: str = "local",
    seen_real: set[str] | None = None,
    cache: ScanCache | None = None,
    progress=None,
) -> dict[tuple[str, str], dict[str, Any]]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    seen = seen_real if seen_real is not None else set()

    if not root.exists():
        return groups

    def group(project: str, session_id: str) -> dict[str, Any]:
        return groups.setdefault(
            (project, session_id),
            {
                "provider": "claude",
                "harness": "cc",
                "id": session_id,
                "project": project,
                "root": root,
                "store": store,
                "files": [],
                "dirs": [],
                "main": [],
                "orphan": False,
                "damaged": None,
                "protect": None,
                "human": [],
                "ignored": [],
                "turns": 0,
                "parsed": [],
            },
        )

    for project_dir in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
        if not project_dir.is_dir():
            continue

        for path in sorted(project_dir.glob("*.jsonl"), key=lambda p: p.name.casefold()):
            if path.name.lower() in IGNORE_FILES:
                continue
            real_key = _real(path)
            if real_key in seen:
                continue
            seen.add(real_key)
            if progress:
                progress(path)

            stem_match = SESSION_ID.search(path.stem)
            fallback_id = stem_match.group(0).lower() if stem_match else path.stem
            try:
                parsed = cache.parse(path) if cache is not None else parse_session_file(path, strict=True)
            except (OSError, ValueError) as e:
                g = group(project_dir.name, fallback_id)
                g["files"].append(path)
                g["main"].append(path)
                g["damaged"] = str(e)
                continue

            sid = parsed.uid or fallback_id
            g = group(project_dir.name, sid)
            g["files"].append(path)
            g["main"].append(path)
            g["parsed"].append(parsed)

        # <project>/<session-id>/{tool-results,subagents,workflows,...}
        for session_dir in sorted(project_dir.iterdir(), key=lambda p: p.name.casefold()):
            if not session_dir.is_dir():
                continue
            if not SESSION_ID.fullmatch(session_dir.name):
                continue

            sid = session_dir.name.lower()
            dir_files = [p for p in session_dir.rglob("*") if p.is_file()]
            real_dir_files = []
            for fp in dir_files:
                rk = _real(fp)
                if rk not in seen:
                    seen.add(rk)
                    real_dir_files.append(fp)
            if not real_dir_files and (project_dir.name, sid) not in groups and not any(session_dir.iterdir()):
                continue

            g = group(project_dir.name, sid)
            g["dirs"].append(session_dir)
            g["files"] += real_dir_files

    for g in groups.values():
        if not g["main"]:
            g["orphan"] = True
            continue
        if g["parsed"]:
            _apply_parsed_metadata(g, g["parsed"])

    return groups


def codex_groups(
    root: Path,
    *,
    store: str = "local",
    seen_real: set[str] | None = None,
    cache: ScanCache | None = None,
    progress=None,
) -> list[dict[str, Any]]:
    sessions: dict[str, dict[str, Any]] = {}
    orphans: list[dict[str, Any]] = []
    seen = seen_real if seen_real is not None else set()

    if not root.exists():
        return []

    for path in sorted(root.rglob("*.jsonl"), key=lambda p: str(p).casefold()):
        if path.name.lower() in IGNORE_FILES:
            continue
        real_key = _real(path)
        if real_key in seen:
            continue
        seen.add(real_key)
        if progress:
            progress(path)

        try:
            parsed = cache.parse(path) if cache is not None else parse_session_file(path, strict=True)
            session_id = parsed.uid
            parent = parsed.parent_uid
            subagent = parsed.subagent
        except (OSError, ValueError) as e:
            orphans.append(
                {
                    "provider": "codex",
                    "harness": "cx",
                    "id": path.stem,
                    "root": root,
                    "store": store,
                    "files": [path],
                    "main": [path],
                    "dirs": [],
                    "orphan": False,
                    "damaged": str(e),
                    "protect": None,
                    "human": [],
                    "ignored": [],
                    "turns": 0,
                    "parsed": [],
                }
            )
            continue

        if not session_id:
            orphans.append(
                {
                    "provider": "codex",
                    "harness": "cx",
                    "id": path.stem,
                    "root": root,
                    "store": store,
                    "files": [path],
                    "main": [path],
                    "dirs": [],
                    "orphan": True,
                    "reason": "no session_meta",
                    "damaged": None,
                    "protect": None,
                    "human": [],
                    "ignored": [],
                    "turns": 0,
                    "parsed": [parsed],
                }
            )
            continue

        s = sessions.setdefault(
            session_id,
            {
                "id": session_id,
                "files": [],
                "parsed": [],
                "parent": parent,
                "subagent": subagent,
            },
        )
        s["files"].append(path)
        s["parsed"].append(parsed)
        s["parent"] = s["parent"] or parent
        s["subagent"] |= subagent

    def root_id(s: dict[str, Any]) -> tuple[str | None, str | None]:
        seen_ids: set[str] = set()
        while s["subagent"]:
            if s["id"] in seen_ids:
                return None, "subagent parent cycle"
            seen_ids.add(s["id"])
            if not s["parent"] or s["parent"] not in sessions:
                return None, f"orphan subagent; parent={s['parent']}"
            s = sessions[s["parent"]]
        return s["id"], None

    groups: dict[str, dict[str, Any]] = {}
    for s in sessions.values():
        root_sid, error = root_id(s)
        if error:
            orphans.append(
                {
                    "provider": "codex",
                    "harness": "cx",
                    "id": s["id"],
                    "root": root,
                    "store": store,
                    "files": s["files"],
                    "main": s["files"],
                    "dirs": [],
                    "orphan": True,
                    "reason": error,
                    "damaged": None,
                    "protect": None,
                    "human": [],
                    "ignored": [],
                    "turns": 0,
                    "parsed": s["parsed"],
                }
            )
            continue

        assert root_sid is not None
        g = groups.setdefault(
            root_sid,
            {
                "provider": "codex",
                "harness": "cx",
                "id": root_sid,
                "root": root,
                "store": store,
                "files": [],
                "main": [],
                "dirs": [],
                "children": 0,
                "orphan": False,
                "damaged": None,
                "protect": None,
                "human": [],
                "ignored": [],
                "turns": 0,
                "parsed": [],
            },
        )
        g["files"] += s["files"]
        if s["id"] == root_sid:
            g["main"] += s["files"]
            g["parsed"] += s["parsed"]
        else:
            g["children"] += 1

    for g in groups.values():
        _apply_parsed_metadata(g, g["parsed"])

    return list(groups.values()) + orphans


def agy_groups(
    root: Path,
    *,
    store: str = "local",
    seen_real: set[str] | None = None,
    cache: ScanCache | None = None,
    progress=None,
) -> list[dict[str, Any]]:
    """Scan an Antigravity root (`.gemini/antigravity` or `.gemini/antigravity-cli`), grouping subagents under their root."""
    brain = root / "brain"
    if not brain.is_dir():
        return []

    summaries = read_agy_summaries(root)
    convs = root / "conversations"
    sessions: dict[str, dict[str, Any]] = {}
    orphans: list[dict[str, Any]] = []

    for conv_dir in sorted(brain.iterdir(), key=lambda p: p.name.casefold()):
        if not conv_dir.is_dir() or not SESSION_ID.fullmatch(conv_dir.name):
            continue
        uid = conv_dir.name.lower()
        logs_dir = conv_dir / ".system_generated" / "logs"
        transcript = logs_dir / "transcript.jsonl"
        if not transcript.is_file():
            alt = logs_dir / "transcript_full.jsonl"
            transcript = alt if alt.is_file() else None

        dedup_target = transcript if transcript is not None else conv_dir
        if seen_real is not None:
            rk = _real(dedup_target)
            if rk in seen_real:
                continue
            seen_real.add(rk)

        if progress:
            progress(dedup_target)

        files = [p for p in conv_dir.rglob("*") if p.is_file()]
        if convs.is_dir():
            files += [p for p in convs.glob(f"{conv_dir.name}.*") if p.is_file()]

        meta = summaries.get(uid)
        parent = meta["parent_id"] if meta else None
        subagent = bool(parent or (meta and meta["nesting_depth"] > 0))

        parsed: ParsedSessionFile | None = None
        damaged: str | None = None
        if transcript is not None:
            try:
                parsed = cache.parse(transcript) if cache is not None else parse_session_file(transcript, strict=True)
            except (OSError, ValueError) as e:
                damaged = str(e)

        sessions[uid] = {
            "id": uid,
            "dir": conv_dir,
            "files": files,
            "transcript": transcript,
            "parsed": [parsed] if parsed is not None else [],
            "damaged": damaged,
            "parent": parent,
            "subagent": subagent,
            "meta": meta,
        }

    def root_id(s: dict[str, Any]) -> tuple[str | None, str | None]:
        seen_ids: set[str] = set()
        while s["subagent"]:
            if s["id"] in seen_ids:
                return None, "subagent parent cycle"
            seen_ids.add(s["id"])
            if not s["parent"] or s["parent"] not in sessions:
                return None, f"orphan subagent; parent={s['parent']}"
            s = sessions[s["parent"]]
        return s["id"], None

    groups: dict[str, dict[str, Any]] = {}
    for s in sessions.values():
        root_sid, error = root_id(s)
        if error:
            orphans.append(
                {
                    "provider": "agy",
                    "harness": "agy",
                    "id": s["id"],
                    "project": root.name,
                    "cwd": s["meta"]["cwd"] if s["meta"] else None,
                    "root": root,
                    "store": store,
                    "files": s["files"],
                    "main": [s["transcript"]] if s["transcript"] is not None else [],
                    "dirs": [s["dir"]],
                    "orphan": True,
                    "reason": error,
                    "damaged": s["damaged"],
                    "protect": None,
                    "human": [],
                    "ignored": [],
                    "turns": 0,
                    "parsed": s["parsed"],
                }
            )
            continue

        assert root_sid is not None
        if root_sid not in groups:
            groups[root_sid] = {
                "provider": "agy",
                "harness": "agy",
                "id": root_sid,
                "project": root.name,
                "cwd": None,
                "root": root,
                "store": store,
                "files": [],
                "main": [],
                "dirs": [],
                "children": 0,
                "orphan": False,
                "damaged": None,
                "protect": None,
                "human": [],
                "ignored": [],
                "turns": 0,
                "parsed": [],
            }

        g = groups[root_sid]
        g["files"] += s["files"]
        g["dirs"].append(s["dir"])
        if s["id"] == root_sid:
            if s["transcript"] is not None:
                g["main"].append(s["transcript"])
            g["parsed"] += s["parsed"]
            if s["damaged"]:
                g["damaged"] = s["damaged"]
        else:
            g["children"] += 1

    for uid, g in groups.items():
        if g["parsed"]:
            _apply_parsed_metadata(g, g["parsed"])
        meta = summaries.get(uid)
        if meta:
            if not g.get("cwd") and meta.get("cwd"):
                g["cwd"] = meta["cwd"]
            if not g.get("title") and meta.get("title"):
                g["title"] = meta["title"]
        if not g["main"] and not g["damaged"]:
            if meta and (meta.get("title") or meta.get("preview") or meta.get("step_count", 0) > 0):
                g["protect"] = "agy conversation without transcript.jsonl"
            else:
                g["orphan"] = True
                g["reason"] = "no transcript.jsonl"

    return list(groups.values()) + orphans


def _scan_generic_root(
    root: Path,
    *,
    store: str,
    seen_real: set[str],
    cache: ScanCache | None,
    progress=None,
) -> list[dict[str, Any]]:
    """Scan an arbitrary archive or snapshot root (e.g., SD.agents/Sessions/260819 or --root)."""
    if not root.exists():
        return []

    found: list[dict[str, Any]] = []
    project_roots: list[Path] = []
    if root.name.lower() == "projects":
        project_roots.append(root)
    else:
        for child in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
            if child.is_dir():
                proj = child / "projects"
                if proj.is_dir():
                    project_roots.append(proj)

    for proj_root in project_roots:
        found += list(
            claude_groups(
                proj_root,
                store=store,
                seen_real=seen_real,
                cache=cache,
                progress=progress,
            ).values()
        )

    remaining_codex: list[Path] = []
    for path in sorted(root.rglob("*.jsonl"), key=lambda p: str(p).casefold()):
        if path.name.lower() in IGNORE_FILES:
            continue
        real_key = _real(path)
        if real_key in seen_real:
            continue
        if "subagents" in {part.lower() for part in path.parts}:
            continue
        seen_real.add(real_key)
        if progress:
            progress(path)
        try:
            parsed = cache.parse(path) if cache is not None else parse_session_file(path, strict=True)
        except (OSError, ValueError) as e:
            found.append(
                {
                    "provider": "unknown",
                    "harness": None,
                    "id": path.stem,
                    "root": root,
                    "store": store,
                    "files": [path],
                    "main": [path],
                    "dirs": [],
                    "orphan": False,
                    "damaged": str(e),
                    "protect": None,
                    "human": [],
                    "ignored": [],
                    "turns": 0,
                    "parsed": [],
                }
            )
            continue

        if parsed.harness == "cx":
            remaining_codex.append(path)
            seen_real.discard(real_key)
            continue

        sid = parsed.uid or path.stem
        g: dict[str, Any] = {
            "provider": _provider(parsed.harness),
            "harness": parsed.harness,
            "id": sid,
            "project": path.parent.name,
            "root": root,
            "store": store,
            "files": [path],
            "main": [path],
            "dirs": [],
            "orphan": not bool(parsed.uid),
            "damaged": None,
            "protect": None,
            "human": [],
            "ignored": [],
            "turns": 0,
            "parsed": [parsed],
        }
        _apply_parsed_metadata(g, [parsed])
        found.append(g)

    if remaining_codex:
        found += codex_groups(
            root,
            store=store,
            seen_real=seen_real,
            cache=cache,
            progress=progress,
        )
    return found


def classify_group(g: dict[str, Any], keep: int = 24) -> tuple[str, str]:
    """Return `(category, reason)` for a session group."""
    hours = g.get("hours")
    if hours is None:
        hours = age_hours(set(g["files"])) if g.get("files") else 0.0
    turns = g.get("turns", 0)

    if g.get("protect"):
        return "protect", str(g["protect"])
    if g.get("human"):
        return "human", g["human"][0]
    if turns and hours < keep:
        return "active", f"written to within {keep}h"
    if g.get("title"):
        return "protect", f"named session: {g['title']}"
    ignored = g.get("ignored") or ()
    if turns >= 10 and any(
        str(x).lower().startswith("this session is being continued from a previous conversation")
        for x in ignored
    ):
        return "protect", "compacted continuation of a human session"
    if g.get("damaged"):
        return "damaged", str(g["damaged"])
    if g.get("orphan"):
        return "orphan", str(g.get("reason") or "no session transcript")
    reason = ignored[0] if ignored else "no human text"
    return "non-human", reason


def prune_empty(directory: Path) -> None:
    if not directory.exists():
        return
    for path in sorted(directory.rglob("*"), reverse=True):
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    if directory.exists() and not any(directory.iterdir()):
        directory.rmdir()


def find_session_by_uid(groups: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Match sessions by exact UID or unambiguous prefix."""
    q = query.strip().lower()
    exact = [g for g in groups if str(g.get("id") or "").lower() == q]
    if exact:
        return exact
    return [g for g in groups if str(g.get("id") or "").lower().startswith(q)]


def _is_clean_claude_filename(path: Path, uid: str) -> bool:
    return path.stem.lower() == uid.lower()


def _unique_archive_path(bucket_root: Path, rel: Path, src: Path) -> Path:
    """Destination inside `bucket_root`; disambiguates with content hash only if a differing file already sits there."""
    dst = bucket_root / rel
    if not dst.exists() or filecmp.cmp(src, dst, shallow=False):
        return dst
    h = evidence_hash(src.read_bytes()).split(":", 1)[1][:8]
    candidate = dst.with_name(f"{dst.stem}.{h}{dst.suffix}")
    n = 1
    while candidate.exists() and not filecmp.cmp(src, candidate, shallow=False):
        candidate = dst.with_name(f"{dst.stem}.{h}.{n}{dst.suffix}")
        n += 1
    return candidate


def _write_jsonl_atomic(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def plan_file_transfer(src: Path, dst: Path, *, merge_on_collision: bool = True) -> tuple[str, Path, Path]:
    """Decide how `src` transfers to `dst` without losing data on collision."""
    if not dst.exists():
        return ("move", src, dst)
    if _real(src) == _real(dst):
        return ("noop", src, dst)
    if filecmp.cmp(src, dst, shallow=False):
        return ("unlink_identical", src, dst)
    if merge_on_collision and src.suffix.lower() == ".jsonl" and dst.suffix.lower() == ".jsonl":
        try:
            p_src = parse_session_file(src, keep_lines=True, compute_hash=True, strict=True)
            p_dst = parse_session_file(dst, keep_lines=True, compute_hash=True, strict=True)
        except (OSError, ValueError):
            raise FileExistsError(dst)
        if p_src.harness == p_dst.harness and p_src.uid and p_src.uid == p_dst.uid:
            compared = compare_transcript_copies(
                [
                    p_src.to_copy_descriptor(source="src"),
                    p_dst.to_copy_descriptor(source="dst"),
                ]
            )
            if compared["status"] == "ready":
                if compared["canonical_source"] == "src":
                    return ("promote_over_prefix", src, dst)
                return ("archive_shorter_src", src, dst)
            raise FileExistsError(f"conflict at {dst}: diverged transcripts for {p_src.uid}")
    raise FileExistsError(dst)


class SessionCleaner:
    """Stateful offline cleaner bound to local harness & archive roots (zero API/DB access)."""

    def __init__(self, config: CleanConfig | None = None):
        cfg = config if config is not None else CleanConfig.defaults()
        self.CLAUDE_ROOT: Path = cfg.claude_root
        self.CODEX_ROOT: Path = cfg.codex_root
        self.AGY_ROOT: Path = cfg.agy_root
        self.AGY_CLI_ROOT: Path = cfg.agy_cli_root
        self.SD_AGENTS_ROOT: Path = cfg.sd_agents_root
        self.ARCHIVE: Path = cfg.archive_root
        self.DEST_ROOT: Path = cfg.dest_root
        self.ORPHAN_ROOT: Path = cfg.orphan_root
        self.DAMAGED_ROOT: Path = cfg.damaged_root
        self.MERGED_ROOT: Path = cfg.merged_root
        self.SD_ROOTS: tuple[str, ...] = tuple(cfg.sd_roots)
        self.CACHE_PATH: Path = cfg.cache_path
        self.KEEP_HOURS: int = cfg.keep_hours
        self.PREVIEW: int = cfg.preview
        self.SHOW_KEPT: bool = cfg.show_kept

    @classmethod
    def from_env(cls) -> SessionCleaner:
        return cls(CleanConfig.from_env())

    # Compatibility static helpers used by TUI helpers (`sessions_clean_tui.build_rows`, etc.)
    _harness = staticmethod(_harness)
    _provider = staticmethod(_provider)
    age_hours = staticmethod(age_hours)
    age = staticmethod(age)
    scan = staticmethod(scan)
    prune_empty = staticmethod(prune_empty)
    find_session_by_uid = staticmethod(find_session_by_uid)
    _plan_file_transfer = staticmethod(plan_file_transfer)
    plan_file_transfer = staticmethod(plan_file_transfer)

    def _agy_roots(self) -> tuple[Path, ...]:
        roots: list[Path] = []
        seen: set[str] = set()
        for root in (self.AGY_ROOT, self.AGY_CLI_ROOT):
            rk = _real(root)
            if rk not in seen:
                seen.add(rk)
                roots.append(root)
        return tuple(roots)

    def claude_groups(
        self,
        root: Path | None = None,
        *,
        store: str = "local",
        seen_real: set[str] | None = None,
        cache: ScanCache | None = None,
        progress=None,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        return claude_groups(
            root if root is not None else self.CLAUDE_ROOT,
            store=store,
            seen_real=seen_real,
            cache=cache,
            progress=progress,
        )

    def codex_groups(
        self,
        root: Path | None = None,
        *,
        store: str = "local",
        seen_real: set[str] | None = None,
        cache: ScanCache | None = None,
        progress=None,
    ) -> list[dict[str, Any]]:
        return codex_groups(
            root if root is not None else self.CODEX_ROOT,
            store=store,
            seen_real=seen_real,
            cache=cache,
            progress=progress,
        )

    def agy_groups(
        self,
        root: Path | None = None,
        *,
        store: str = "local",
        seen_real: set[str] | None = None,
        cache: ScanCache | None = None,
        progress=None,
    ) -> list[dict[str, Any]]:
        return agy_groups(
            root if root is not None else self.AGY_ROOT,
            store=store,
            seen_real=seen_real,
            cache=cache,
            progress=progress,
        )

    def classify_group(self, g: dict[str, Any], keep: int | None = None) -> tuple[str, str]:
        return classify_group(g, keep=self.KEEP_HOURS if keep is None else keep)

    def collect_sessions(
        self,
        *,
        scope: str = "local",
        extra_roots: list[Path] | None = None,
        use_cache: bool = True,
        progress=None,
    ) -> list[dict[str, Any]]:
        """Collect session groups across local harnesses, SD.agents, or custom roots with symlink deduplication."""
        seen_real: set[str] = set()
        groups: list[dict[str, Any]] = []

        with ScanCache(path=self.CACHE_PATH, enabled=use_cache) as cache:
            if scope in ("local", "all"):
                groups += list(
                    self.claude_groups(
                        self.CLAUDE_ROOT,
                        store="local",
                        seen_real=seen_real,
                        cache=cache,
                        progress=progress,
                    ).values()
                )
                groups += self.codex_groups(
                    self.CODEX_ROOT,
                    store="local",
                    seen_real=seen_real,
                    cache=cache,
                    progress=progress,
                )
                for agy_root in self._agy_roots():
                    groups += self.agy_groups(
                        agy_root,
                        store="local",
                        seen_real=seen_real,
                        cache=cache,
                        progress=progress,
                    )

            if scope in ("sd-agents", "all"):
                for rel in self.SD_ROOTS:
                    sd_path = self.SD_AGENTS_ROOT / rel
                    if not sd_path.exists():
                        continue
                    low = rel.lower().replace("\\", "/")
                    if low.endswith("projects"):
                        groups += list(
                            self.claude_groups(
                                sd_path,
                                store=f"sd-agents/{rel}",
                                seen_real=seen_real,
                                cache=cache,
                                progress=progress,
                            ).values()
                        )
                    elif "codex" in low:
                        groups += self.codex_groups(
                            sd_path,
                            store=f"sd-agents/{rel}",
                            seen_real=seen_real,
                            cache=cache,
                            progress=progress,
                        )
                    else:
                        groups += _scan_generic_root(
                            sd_path,
                            store=f"sd-agents/{rel}",
                            seen_real=seen_real,
                            cache=cache,
                            progress=progress,
                        )

            for custom in extra_roots or []:
                groups += _scan_generic_root(
                    custom,
                    store=str(custom),
                    seen_real=seen_real,
                    cache=cache,
                    progress=progress,
                )

        for g in groups:
            paths = set(g["files"]) or set(g.get("dirs") or ())
            g["hours"] = age_hours(paths) if paths else 0.0
        return groups

    def _is_active_root(self, path: Path) -> bool:
        rp = _real(path)
        for active_root in (
            self.CLAUDE_ROOT,
            self.CODEX_ROOT,
            *self._agy_roots(),
            self.SD_AGENTS_ROOT / "dotClaude" / "projects",
            self.SD_AGENTS_ROOT / "dotCodex" / "sessions",
        ):
            if active_root.exists():
                ra = _real(active_root)
                if rp.startswith(ra + os.sep) or rp == ra:
                    return True
        return False

    def _copy_priority(self, copy: dict[str, Any], harness: str, uid: str) -> tuple[int, int, int, int]:
        path = Path(copy["path"])
        active = 1 if self._is_active_root(path) else 0
        clean = 1 if (harness != "cc" or _is_clean_claude_filename(path, uid)) else 0
        has_dir = 1 if copy.get("companion_dir") else 0
        return (active, clean, has_dir, -len(str(path)))

    def find_duplicates(self, groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Find all `(harness, uid)` conversations with >1 distinct physical transcript file and compare them live."""
        by_key: dict[tuple[str, str], list[tuple[Path, dict[str, Any]]]] = defaultdict(list)

        for g in groups:
            if g.get("damaged") or g.get("orphan"):
                continue
            harness = g.get("harness") or _harness(g.get("provider"))
            uid = (g.get("id") or "").strip().lower()
            if not harness or not uid:
                continue
            for main_path in g.get("main") or ():
                if main_path.exists():
                    by_key[(harness, uid)].append((main_path, g))

        duplicates: list[dict[str, Any]] = []
        for (harness, uid), entries in sorted(by_key.items()):
            unique_entries: list[tuple[Path, dict[str, Any]]] = []
            seen: set[str] = set()
            for p, g in entries:
                rk = _real(p)
                if rk not in seen:
                    seen.add(rk)
                    unique_entries.append((p, g))
            if len(unique_entries) < 2:
                continue

            descriptors: list[dict[str, Any]] = []
            meta_by_src: dict[str, dict[str, Any]] = {}
            parse_errors: list[str] = []

            for p, g in unique_entries:
                try:
                    parsed = parse_session_file(p, keep_lines=True, compute_hash=True, strict=True)
                except (OSError, ValueError) as e:
                    parse_errors.append(f"{p}: {e}")
                    continue
                src = str(p)
                descriptors.append(parsed.to_copy_descriptor(source=src))
                comp_dir = p.parent / uid if (harness == "cc" and (p.parent / uid).is_dir()) else None
                meta_by_src[src] = {
                    "path": p,
                    "resolved": _real(p),
                    "size": p.stat().st_size,
                    "lines": parsed.line_count,
                    "turns": parsed.turns,
                    "span_start": parsed.span_start,
                    "span_end": parsed.span_end,
                    "display_name": parsed.display_name,
                    "typed_topic": parsed.typed_topic,
                    "cwd": parsed.cwd or g.get("cwd"),
                    "project": g.get("project") or p.parent.name,
                    "store": g.get("store") or "",
                    "group": g,
                    "companion_dir": comp_dir,
                    "content_hash": parsed.content_hash,
                }

            if len(descriptors) < 2:
                continue

            compared = diff_transcript_copies(descriptors)
            copies_info: list[dict[str, Any]] = []
            for c in compared["copies"]:
                info = {**meta_by_src[c["source"]], "relation": c["relation"], "records": c["records"]}
                if "divergence" in c:
                    info["divergence"] = c["divergence"]
                copies_info.append(info)

            canonical_path: Path | None = None
            target_path: Path | None = None
            if compared["status"] == "ready":
                top_copies = [
                    c for c in copies_info if c["relation"] in ("canonical", "identical", "same_records")
                ]
                winner = max(top_copies, key=lambda c: self._copy_priority(c, harness, uid))
                canonical_path = winner["path"]
                for c in copies_info:
                    if c["path"] == canonical_path:
                        c["relation"] = "canonical"
                    elif c["relation"] == "canonical":
                        c["relation"] = "identical" if c["content_hash"] == winner["content_hash"] else "same_records"

                if harness == "cc" and not _is_clean_claude_filename(canonical_path, uid):
                    target_path = canonical_path.parent / f"{uid}.jsonl"
                else:
                    target_path = canonical_path

            duplicates.append(
                {
                    "harness": harness,
                    "provider": _provider(harness),
                    "uid": uid,
                    "status": compared["status"],
                    "canonical_path": canonical_path,
                    "target_path": target_path,
                    "copies": copies_info,
                    "groups": [g for _, g in unique_entries],
                    "errors": parse_errors,
                }
            )

        return duplicates

    def _relative_for_archive(self, path: Path, root: Path | None = None) -> Path:
        bases = [
            (Path(".claude") / "projects", self.CLAUDE_ROOT),
            (Path(".codex") / "sessions", self.CODEX_ROOT),
            *[(Path(".gemini") / ar.name, ar) for ar in self._agy_roots()],
            (Path("sd-agents"), self.SD_AGENTS_ROOT),
        ]
        for label, base in bases:
            if base.exists():
                try:
                    return label / path.relative_to(base)
                except ValueError:
                    pass
                try:
                    return label / path.resolve().relative_to(base.resolve())
                except (OSError, ValueError):
                    pass
        if root is not None:
            try:
                return Path(root.name) / path.relative_to(root)
            except ValueError:
                pass
        return Path(path.parent.name) / path.name

    def _merge_companion_dir(self, src_dir: Path, dst_dir: Path, *, dry_run: bool) -> list[dict[str, str]]:
        actions: list[dict[str, str]] = []
        if not src_dir.is_dir() or _real(src_dir) == _real(dst_dir):
            return actions
        for src_file in sorted(p for p in src_dir.rglob("*") if p.is_file()):
            rel = src_file.relative_to(src_dir)
            dst_file = dst_dir / rel
            if not dst_file.exists():
                actions.append({"op": "move_companion", "src": str(src_file), "dst": str(dst_file)})
                if not dry_run:
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src_file), str(dst_file))
            elif filecmp.cmp(src_file, dst_file, shallow=False):
                actions.append({"op": "unlink_identical_companion", "src": str(src_file), "dst": str(dst_file)})
                if not dry_run:
                    src_file.unlink()
            else:
                arch = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(src_file), src_file)
                actions.append({"op": "archive_companion", "src": str(src_file), "dst": str(arch)})
                if not dry_run:
                    arch.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src_file), str(arch))
        if not dry_run and src_dir.exists():
            prune_empty(src_dir)
        return actions

    def merge_duplicate_group(
        self,
        dup: dict[str, Any],
        *,
        dry_run: bool = True,
        resolution: str | None = None,
        keep_path: Path | None = None,
    ) -> dict[str, Any]:
        """Merge a multi-copy duplicate session group safely."""
        uid = dup["uid"]
        harness = dup["harness"]
        copies = dup["copies"]
        if len(copies) < 2:
            return {"uid": uid, "status": "noop", "actions": []}

        if resolution is None:
            if dup["status"] != "ready":
                raise ValueError(
                    f"conflict on {harness} {uid}: diverged copies require explicit resolution ('keep' or 'stitch')"
                )
            canonical = dup["canonical_path"]
            target = dup["target_path"] or canonical
        elif resolution in ("keep", "stitch"):
            if keep_path is not None:
                chosen = next((c for c in copies if _real(c["path"]) == _real(keep_path)), None)
                if chosen is None:
                    raise ValueError(f"keep_path {keep_path} is not among copies of {uid}")
            else:
                chosen = max(
                    copies,
                    key=lambda c: (
                        0 if c.get("relation") == "superseded" else 1,
                        c["records"],
                        self._copy_priority(c, harness, uid),
                    ),
                )
            canonical = chosen["path"]
            target = (
                canonical.parent / f"{uid}.jsonl"
                if (harness == "cc" and not _is_clean_claude_filename(canonical, uid))
                else canonical
            )
        else:
            raise ValueError(f"unsupported merge resolution: {resolution!r}")

        assert canonical is not None and target is not None
        actions: list[dict[str, str]] = []
        touched: list[Path] = [c["path"] for c in copies] + [target]

        if resolution == "stitch":
            base_parsed = parse_session_file(canonical, keep_lines=True, strict=True)
            merged_records = list(base_parsed.lines)
            for c in copies:
                if _real(c["path"]) == _real(canonical):
                    continue
                other_parsed = parse_session_file(c["path"], keep_lines=True, strict=True)
                merged_records = merge_transcript_records(
                    harness,
                    merged_records,
                    other_parsed.lines,
                    target_uid=uid,
                    same_session=True,
                )
            for c in copies:
                src = c["path"]
                arch = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(src), src)
                if _real(src) == _real(target):
                    actions.append({"op": "backup_original", "src": str(src), "dst": str(arch)})
                    if not dry_run:
                        arch.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(str(src), str(arch))
                else:
                    actions.append({"op": "archive_merged_copy", "src": str(src), "dst": str(arch)})
                    if not dry_run:
                        arch.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src), str(arch))
            actions.append(
                {
                    "op": "write_stitched",
                    "src": str(canonical),
                    "dst": str(target),
                    "records": str(len(merged_records)),
                }
            )
            if not dry_run:
                _write_jsonl_atomic(target, merged_records)
        else:
            if _real(canonical) != _real(target):
                if target.exists():
                    arch_target = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(target), target)
                    actions.append({"op": "archive_superseded", "src": str(target), "dst": str(arch_target)})
                    if not dry_run:
                        arch_target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(target), str(arch_target))
                actions.append({"op": "promote_canonical", "src": str(canonical), "dst": str(target)})
                if not dry_run:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(canonical), str(target))

            for c in copies:
                src = c["path"]
                if _real(src) in (_real(canonical), _real(target)):
                    continue
                arch = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(src), src)
                if arch.exists() and filecmp.cmp(src, arch, shallow=False):
                    actions.append({"op": "unlink_archived_duplicate", "src": str(src), "dst": str(arch)})
                    if not dry_run:
                        src.unlink()
                else:
                    actions.append({"op": "archive_duplicate", "src": str(src), "dst": str(arch)})
                    if not dry_run:
                        arch.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src), str(arch))

        if harness == "cc":
            target_comp = target.parent / uid
            for c in copies:
                comp = c.get("companion_dir")
                if comp and _real(comp) != _real(target_comp):
                    actions += self._merge_companion_dir(comp, target_comp, dry_run=dry_run)

        if not dry_run:
            for c in copies:
                parent = c["path"].parent
                if parent.exists() and parent != target.parent:
                    try:
                        if not any(parent.iterdir()):
                            parent.rmdir()
                    except OSError:
                        pass
            ScanCache(path=self.CACHE_PATH).invalidate(touched)

        return {
            "uid": uid,
            "harness": harness,
            "target": str(target),
            "dry_run": dry_run,
            "resolution": resolution or "auto",
            "actions": actions,
        }

    def combine_sessions(
        self,
        target_group: dict[str, Any],
        source_groups: list[dict[str, Any]],
        *,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Combine one or more distinct same-harness sessions into `target_group`, archiving originals to `MERGED_ROOT`."""
        if not source_groups:
            raise ValueError("combine requires at least one source session")
        if target_group.get("damaged") or target_group.get("orphan") or not target_group.get("main"):
            raise ValueError(f"target session {target_group.get('id')} is not a readable transcript")

        harness = target_group.get("harness") or _harness(target_group.get("provider"))
        target_uid = target_group["id"]
        target_path: Path = target_group["main"][0]
        target_parsed = parse_session_file(target_path, keep_lines=True, strict=True)
        merged = list(target_parsed.lines)
        lines_before = len(merged)

        source_paths: list[Path] = []
        source_dirs: list[Path] = []
        for sg in source_groups:
            if sg.get("damaged") or sg.get("orphan") or not sg.get("main"):
                raise ValueError(f"source session {sg.get('id')} is not a readable transcript")
            src_harness = sg.get("harness") or _harness(sg.get("provider"))
            if src_harness != harness:
                raise ValueError(f"cannot combine different harnesses: {harness} and {src_harness}")
            for sp in sg["main"]:
                if _real(sp) == _real(target_path):
                    continue
                src_parsed = parse_session_file(sp, keep_lines=True, strict=True)
                merged = merge_transcript_records(
                    harness,
                    merged,
                    src_parsed.lines,
                    target_uid=target_uid,
                    same_session=False,
                )
                source_paths.append(sp)
            source_dirs += list(sg.get("dirs") or ())
            for fp in sg.get("files") or ():
                if fp not in sg["main"] and fp not in source_paths:
                    source_paths.append(fp)

        actions: list[dict[str, str]] = []
        backup = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(target_path), target_path)
        actions.append({"op": "backup_target", "src": str(target_path), "dst": str(backup)})
        actions.append(
            {"op": "write_combined", "src": str(target_path), "dst": str(target_path), "records": str(len(merged))}
        )

        if not dry_run:
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(target_path), str(backup))
            _write_jsonl_atomic(target_path, merged)

        if harness == "cc":
            target_comp = target_path.parent / target_uid
            for sdir in source_dirs:
                actions += self._merge_companion_dir(sdir, target_comp, dry_run=dry_run)

        for sp in source_paths:
            if not sp.exists():
                continue
            arch = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(sp), sp)
            actions.append({"op": "archive_combined_source", "src": str(sp), "dst": str(arch)})
            if not dry_run:
                arch.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(sp), str(arch))

        if not dry_run:
            for sdir in source_dirs:
                if sdir.exists():
                    prune_empty(sdir)
            ScanCache(path=self.CACHE_PATH).invalidate([target_path, *source_paths])

        return {
            "target_uid": target_uid,
            "target_path": str(target_path),
            "harness": harness,
            "lines_before": lines_before,
            "lines_after": len(merged),
            "lines_added": len(merged) - lines_before,
            "dry_run": dry_run,
            "actions": actions,
        }

    def destination(self, g: dict[str, Any], path: Path) -> Path:
        if g["damaged"]:
            root = self.DAMAGED_ROOT
        elif g["orphan"]:
            root = self.ORPHAN_ROOT
        else:
            root = self.DEST_ROOT

        if g["provider"] == "claude":
            base = g.get("root") or self.CLAUDE_ROOT
            try:
                rel = path.relative_to(base)
            except ValueError:
                rel = Path(g.get("project") or path.parent.name) / path.name
            return root / ".claude" / "projects" / rel

        if g["provider"] == "agy":
            base = g.get("root") or self.AGY_ROOT
            try:
                rel = path.relative_to(base)
            except ValueError:
                rel = Path(path.name)
            return root / ".gemini" / base.name / rel

        base = g.get("root") or self.CODEX_ROOT
        try:
            rel = path.relative_to(base)
        except ValueError:
            rel = path.name
        return root / ".codex" / "sessions" / rel

    def move_group(self, g: dict[str, Any], dry_run: bool) -> list[Path]:
        """Move a cleanup candidate group into its archive bucket, handling prefix/identical collisions safely."""
        plan = [
            plan_file_transfer(src, self.destination(g, src), merge_on_collision=True)
            for src in sorted(set(g["files"]))
        ]
        archived = [src for op, src, _ in plan if op in ("unlink_identical", "archive_shorter_src")]

        if dry_run:
            return archived

        touched: list[Path] = []
        for op, src, dst in plan:
            touched += [src, dst]
            if op == "move":
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
            elif op == "unlink_identical":
                src.unlink()
            elif op == "promote_over_prefix":
                arch_old = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(dst), dst)
                arch_old.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), str(arch_old))
                shutil.move(str(src), str(dst))
            elif op == "archive_shorter_src":
                arch_src = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(src), src)
                arch_src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(arch_src))

        for directory in g.get("dirs", []):
            prune_empty(directory)

        ScanCache(path=self.CACHE_PATH).invalidate(touched)
        return archived

    def resolve_move_destination(self, g: dict[str, Any], target: str, src: Path) -> Path:
        """Resolve a destination spec (`_human`, `_session`, `_readable`, `_merged`, `sd-agents`, project name, or dir path)."""
        buckets = {
            "_human": self.DEST_ROOT,
            "human": self.DEST_ROOT,
            "_session": self.ORPHAN_ROOT,
            "orphan": self.ORPHAN_ROOT,
            "_readable": self.DAMAGED_ROOT,
            "damaged": self.DAMAGED_ROOT,
            "_merged": self.MERGED_ROOT,
            "merged": self.MERGED_ROOT,
        }
        low = target.strip().lower()
        if low in buckets:
            bucket_root = buckets[low]
            if g["provider"] == "claude":
                base = g.get("root") or self.CLAUDE_ROOT
                try:
                    rel = src.relative_to(base)
                except ValueError:
                    rel = Path(g.get("project") or src.parent.name) / src.name
                return bucket_root / ".claude" / "projects" / rel
            if g["provider"] == "agy":
                base = g.get("root") or self.AGY_ROOT
                try:
                    rel = src.relative_to(base)
                except ValueError:
                    rel = Path(src.name)
                return bucket_root / ".gemini" / base.name / rel
            base = g.get("root") or self.CODEX_ROOT
            try:
                rel = src.relative_to(base)
            except ValueError:
                rel = Path(src.name)
            return bucket_root / ".codex" / "sessions" / rel

        if low == "sd-agents":
            if g["provider"] == "claude":
                base = g.get("root") or self.CLAUDE_ROOT
                try:
                    rel = src.relative_to(base)
                except ValueError:
                    rel = Path(g.get("project") or src.parent.name) / src.name
                return self.SD_AGENTS_ROOT / "dotClaude" / "projects" / rel
            if g["provider"] == "agy":
                base = g.get("root") or self.AGY_ROOT
                try:
                    rel = src.relative_to(base)
                except ValueError:
                    rel = Path(src.name)
                return self.SD_AGENTS_ROOT / "dotAGY" / base.name / rel
            base = g.get("root") or self.CODEX_ROOT
            try:
                rel = src.relative_to(base)
            except ValueError:
                rel = Path(src.name)
            return self.SD_AGENTS_ROOT / "dotCodex" / "sessions" / rel

        if g["provider"] == "claude" and "/" not in target and "\\" not in target and ":" not in target:
            dest_dir = self.CLAUDE_ROOT / target
        else:
            dest_dir = Path(target).expanduser()

        if g["provider"] == "claude":
            project_root = (g.get("root") or self.CLAUDE_ROOT) / (g.get("project") or "")
            try:
                rel = src.relative_to(project_root)
                return dest_dir / rel
            except ValueError:
                return dest_dir / src.name

        base = g.get("root") or self.CODEX_ROOT
        try:
            rel = src.relative_to(base)
            return dest_dir / rel
        except ValueError:
            return dest_dir / src.name

    def move_session(self, g: dict[str, Any], target: str, *, dry_run: bool = True) -> dict[str, Any]:
        """Move a session group (main JSONL + companion dirs + subagents) to `target` with safe collision handling."""
        plan = [
            plan_file_transfer(src, self.resolve_move_destination(g, target, src), merge_on_collision=True)
            for src in sorted(set(g["files"]))
            if src.exists()
        ]
        actions = [{"op": op, "src": str(src), "dst": str(dst)} for op, src, dst in plan]
        if dry_run:
            return {"uid": g["id"], "target": target, "dry_run": True, "actions": actions}

        touched: list[Path] = []
        for op, src, dst in plan:
            touched += [src, dst]
            if op == "move":
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
            elif op == "unlink_identical":
                src.unlink()
            elif op == "promote_over_prefix":
                arch_old = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(dst), dst)
                arch_old.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), str(arch_old))
                shutil.move(str(src), str(dst))
            elif op == "archive_shorter_src":
                arch_src = _unique_archive_path(self.MERGED_ROOT, self._relative_for_archive(src), src)
                arch_src.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(arch_src))

        for directory in g.get("dirs", []):
            prune_empty(directory)
        ScanCache(path=self.CACHE_PATH).invalidate(touched)
        return {"uid": g["id"], "target": target, "dry_run": False, "actions": actions}

    def clean_groups(
        self,
        groups: list[dict[str, Any]],
        *,
        keep: int | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Classify and archive non-human/orphan/damaged groups, returning structured entries, counts, and duplicates."""
        eff_keep = self.KEEP_HOURS if keep is None else keep
        duplicates_list = self.find_duplicates(groups)
        counts = dict.fromkeys(
            ("non-human", "orphans", "damaged", "duplicates", "files", "kept", "active", "protected", "errors"),
            0,
        )
        entries: list[dict[str, Any]] = []
        key_for = {"protect": "protected", "active": "active", "damaged": "damaged", "orphan": "orphans", "non-human": "non-human"}

        for g in sorted(groups, key=lambda x: (x["provider"], x["id"])):
            paths = set(g["files"])
            hrs = g.get("hours", age_hours(paths) if paths else 0.0)
            turns = g.get("turns", 0)
            cat, reason = self.classify_group(g, keep=eff_keep)
            if cat == "human":
                counts["kept"] += 1
                if self.SHOW_KEPT:
                    entries.append({"category": cat, "provider": g["provider"], "hours": hrs, "turns": turns, "reason": reason, "archived": [], "error": None})
                continue
            counts[key_for[cat]] += 1
            entry: dict[str, Any] = {"category": cat, "provider": g["provider"], "hours": hrs, "turns": turns, "reason": reason, "archived": [], "error": None}
            if cat not in ("protect", "active"):
                counts["files"] += len(paths)
                try:
                    archived = self.move_group(g, dry_run)
                    counts["duplicates"] += len(archived)
                    entry["archived"] = archived
                except (OSError, ValueError) as exc:
                    counts["errors"] += 1
                    entry["error"] = str(exc)
            entries.append(entry)

        return {"entries": entries, "counts": counts, "duplicates": duplicates_list}
