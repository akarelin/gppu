"""Shared LLM log archive candidate classifier, zero-extraction inspector, and selective extractor.

Reuses `gppu.fs.archives` (`list_archive`, `detect_archive_format`) and `gppu.sessions.registry`
so Dagster26 (`sessions`) and local CLI/TUI tools (`RAN/Hosts/tui/sessions-clean.py`) share the
exact same archive candidate rules, zero-extraction inspection, and selective extraction logic.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse, urlunparse
from uuid import uuid5
from zoneinfo import ZoneInfo

from ..core import Flags, READ_ONLY, Shard, ShardUUID, Span, Status
from ..fs.archives import (
    DEFAULT_MAX_MEMBERS,
    DEFAULT_MAX_STREAM_BYTES,
    ArchiveListing,
    detect_archive_format,
    is_offline_placeholder,
    list_archive,
    read_gppufs_sidecar,
)
from ..fs.handlers import ExportHandler, NAMESPACE
from .registry import (
    CONFLICT_DATA_ARCHIVE_SUFFIX_SQL,
    CONFLICT_FLAGS_SQL,
    CONFLICT_META_SQL,
    CONFLICT_STATUS_SQL,
    enforce_retired_session_fields,
    first_line,
    is_retired_session_title,
    merge_file_entry_preserving_read_at,
    normalize_harness,
    normalize_session_uid,
    parse_session_file,
    reconstruct_session,
    strip_nul,
    valid_session_time,
)

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
AGENT_STEM_RE = re.compile(r"^agent-([0-9a-z_-]+)$", re.I)
HERMES_SESSION_RE = re.compile(r"^(session_[0-9a-z_-]+)\.json$", re.I)
EXPORT_JSON_RE = re.compile(r"^(?:\d{6,8}[ _-]+)?conversations(?:-\d+)?\.json$", re.I)
CHATGPT_EXPORT_ZIP_RE = re.compile(
    r"(?:[0-9a-f]{32,64}-\d{4}-\d{2}-\d{2}-.*|conversations__[0-9a-f]{32,64}-chatgpt-.*)\.zip$",
    re.I,
)
CLAUDE_EXPORT_ZIP_RE = re.compile(
    r"data-(?:\d{4}-\d{2}-\d{2}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}).*\.zip$",
    re.I,
)
TAKEOUT_GEMINI_RE = re.compile(r"(?:^|/)my activity/gemini apps/myactivity\.(?:json|html)$", re.I)

EXCLUDED_MEMBER_DIRS: frozenset[str] = frozenset({
    "node_modules",
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "site-packages",
    "claude.not",
    "backups",
    "sessions-samples",
    "telemetry",
    "cache",
    ".cache",
    "cromium",
    "chromium",
    "chrome",
    "firefox",
    "indexeddb",
    "leveldb",
    ".synologyworkingdirectory",
})

IGNORED_MEMBER_NAMES: frozenset[str] = frozenset({
    "journal.jsonl",
    "history.jsonl",
    "events.jsonl",
    "telemetry.jsonl",
    "metrics.jsonl",
    "debug.jsonl",
    "audit.jsonl",
    "stats-cache.json",
    "settings.json",
    "settings.local.json",
    ".credentials.json",
    "oauth_creds.json",
    "projects.json",
    "mcp-needs-auth-cache.json",
    "package.json",
    "tsconfig.json",
    "manifest.json",
    "login_history.json",
    "users.json",
    "memories.json",
    "user.json",
    "model_comparisons.json",
    "message_feedback.json",
    "shared_conversations.json",
})

ARCHIVE_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"hermes-teams-app\.zip$", re.I),
    re.compile(r"cromium_profiles\.tar\.gz$", re.I),
    re.compile(r"uo-(?:site|ontology)[^/]*\.tar\.gz$", re.I),
    re.compile(r"ecobee-hvac", re.I),
    re.compile(r"(?:^|/)skills\.tar\.gz$", re.I),
    re.compile(r"(?:^|/)(?:node_modules|\.venv|venv|site-packages)/", re.I),
    re.compile(r"teams chat export|facebook_chat|slack-export|imessage|contacts.*vcf|apple.?health|healthkit|hearthstone|ticktick|moves_export|ical\.zip|plaud|telegram-", re.I),
    re.compile(r"vbcable|voicemeeter|keepass|logioptions|fuseki|protege|neo4j|nircmd|parallels|acrobat|driver|installer|setup|dvr-scan|owlgred|gparted|xposed|azcopy|rarlinux", re.I),
    re.compile(r"i sing the body agentic|agent sdk main|standalone.*dashboard|confluence_export|emails\.zip", re.I),
    re.compile(r"result-atl-batch|obsidian-duplicates|toroidal-attention", re.I),
)

ARCHIVE_STRONG_LLM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|/)prsvtr[^/]*\.(?:rar|zip|tar(?:\.(?:gz|bz2|xz))?|tgz)$", re.I),
    re.compile(r"(?:^|/)preserved[^/]*\.(?:rar|zip|tar(?:\.(?:gz|bz2|xz))?|tgz)$", re.I),
    re.compile(r"(?:^|/)jsonl\.(?:rar|zip|tar(?:\.(?:gz|bz2|xz))?|tgz)$", re.I),
    re.compile(r"(?:^|/)\.hermes\.(?:rar|zip|tar(?:\.(?:gz|bz2|xz))?|tgz)$", re.I),
    re.compile(r"/(?:llms|llms\.sessions|dotclaude|dotcodex|sd\.agents|chatgpt|claude|codex|hermes|openclaw|antigravity)/", re.I),
    re.compile(r"backup of openai and claude", re.I),
    CHATGPT_EXPORT_ZIP_RE,
    CLAUDE_EXPORT_ZIP_RE,
    re.compile(r"(?:claude|codex|chatgpt|openai|anthropic|hermes|openclaw|antigravity|llm|session).*\.(?:zip|rar|tar|tgz|tar\.gz|tar\.bz2|tar\.xz)$", re.I),
)


@dataclass(frozen=True)
class ArchiveSessionMember:
    """One session or conversation-export file discovered inside an archive (zero extraction)."""

    member_path: str
    member_kind: str  # "jsonl" | "export_json" | "hermes_json"
    harness_hint: str | None
    uid_hint: str | None
    size: int
    modified_at: datetime | None = None
    enclosing_archive_path: str = ""
    depth: int = 0
    encrypted: bool = False


@dataclass
class SessionArchiveReport:
    """Zero-extraction candidate inspection report for one archive file."""

    archive_path: str
    archive_format: str
    archive_size: int | None
    modified_at: datetime | None
    classification: str
    indexed: bool
    total_members: int
    session_members: tuple[ArchiveSessionMember, ...] = ()
    by_kind: dict[str, int] = field(default_factory=dict)
    by_harness: dict[str, int] = field(default_factory=dict)
    unique_uid_hints: int = 0
    already_in_d26: int = 0
    missing_from_d26: int = 0
    in_since_window: int = 0
    span_start: datetime | None = None
    span_end: datetime | None = None
    truncated: bool = False
    skipped_reason: str | None = None
    error: str | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "archive_path": self.archive_path,
            "archive_format": self.archive_format,
            "archive_size": self.archive_size,
            "modified_at": self.modified_at.isoformat() if self.modified_at else None,
            "classification": self.classification,
            "indexed": self.indexed,
            "total_members": self.total_members,
            "session_members_count": len(self.session_members),
            "by_kind": dict(self.by_kind),
            "by_harness": dict(self.by_harness),
            "unique_uid_hints": self.unique_uid_hints,
            "already_in_d26": self.already_in_d26,
            "missing_from_d26": self.missing_from_d26,
            "in_since_window": self.in_since_window,
            "span_start": self.span_start.isoformat() if self.span_start else None,
            "span_end": self.span_end.isoformat() if self.span_end else None,
            "truncated": self.truncated,
            "skipped_reason": self.skipped_reason,
            "error": self.error,
        }


def is_probable_llm_archive_uri(uri_or_path: str) -> bool:
    """Return True when an archive path/URI looks like a real LLM session or export archive (excluding software/noise)."""
    text = str(uri_or_path or "").strip().replace("\\", "/")
    if not text or detect_archive_format(text) is None:
        return False
    for pat in ARCHIVE_NOISE_PATTERNS:
        if pat.search(text):
            return False
    return any(pat.search(text) for pat in ARCHIVE_STRONG_LLM_PATTERNS)


def _infer_harness_from_member_path(norm_path: str, archive_hint: str = "") -> str | None:
    low = norm_path.lower()
    arc_low = archive_hint.lower()
    if "/.claude/" in f"/{low}" or "/dotclaude/" in f"/{low}" or "claude-code" in low or "claude_code" in low:
        return "cc"
    if "/.codex/" in f"/{low}" or "/dotcodex/" in f"/{low}" or "rollout-" in low:
        return "cx"
    if "/.hermes/" in f"/{low}" or "/hermes/" in f"/{low}":
        return "hermes"
    if "/.openclaw/" in f"/{low}" or "/openclaw/" in f"/{low}":
        return "openclaw"
    if "/dotagy/" in f"/{low}" or "/antigravity/" in f"/{low}":
        return "agy"
    if "/.gemini/" in f"/{low}" or "/gemini/" in f"/{low}":
        return "gemini"
    base = posixpath.basename(low)
    if base.startswith("cc-") or base.startswith("-home-") or base.startswith("-users-") or re.match(r"^[a-z]--", base):
        return "cc"
    if base.startswith("cx-"):
        return "cx"
    if base.startswith("agent-"):
        return "cc"
    if EXPORT_JSON_RE.match(base):
        if "claude" in low or "anthropic" in low or CLAUDE_EXPORT_ZIP_RE.search(arc_low) or "claude" in arc_low:
            return "claude_ai"
        if "chatgpt" in low or "openai" in low or CHATGPT_EXPORT_ZIP_RE.search(arc_low) or "chatgpt" in arc_low or "openai" in arc_low:
            return "chatgpt"
    return None


def _extract_uid_hint(norm_path: str, member_kind: str) -> str | None:
    base = posixpath.basename(norm_path)
    low_base = base.lower()
    if low_base.endswith(".jsonl.zst"):
        stem = base[:-10]
    elif low_base.endswith(".zst") and ".jsonl" in low_base:
        stem = base[: low_base.index(".jsonl")]
    elif low_base.endswith(".jsonl"):
        stem = base[:-6]
    elif low_base.endswith(".json"):
        stem = base[:-5]
    else:
        stem = base
    if member_kind == "export_json":
        return None
    if member_kind == "hermes_json":
        m_h = HERMES_SESSION_RE.match(base)
        if m_h:
            return m_h.group(1)
    m_agent = AGENT_STEM_RE.match(stem)
    if m_agent:
        parts = [p for p in norm_path.split("/") if p]
        for seg in reversed(parts[:-1]):
            m_pu = UUID_RE.search(seg)
            if m_pu:
                return f"{m_pu.group(0).lower()}#agent-{m_agent.group(1)}"
        return f"agent-{m_agent.group(1)}"
    uuids = UUID_RE.findall(stem)
    if uuids:
        uid_norm, _, _, _ = normalize_session_uid(uuids[-1])
        return uid_norm or uuids[-1].lower()
    return None


def classify_archive_member(
    member_path: str,
    *,
    archive_name: str = "",
) -> tuple[str, str | None, str | None] | None:
    """Classify one archive member path into `(member_kind, harness_hint, uid_hint)` or `None` if not an LLM session."""
    norm = str(member_path or "").strip().replace("\\", "/").lstrip("/")
    if not norm or norm.endswith("/"):
        return None
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None
    base = parts[-1]
    base_low = base.lower()
    if base_low in IGNORED_MEMBER_NAMES:
        return None
    if any(seg.lower() in EXCLUDED_MEMBER_DIRS for seg in parts[:-1]):
        return None

    if EXPORT_JSON_RE.match(base_low):
        # Avoid unrelated `conversations.json` inside browser/social dumps.
        low = norm.lower()
        if any(tok in low for tok in ("slack", "teams", "imessage", "telegram", "facebook", "whatsapp", "discord")):
            return None
        harness_hint = _infer_harness_from_member_path(norm, archive_name)
        return ("export_json", harness_hint, None)

    if TAKEOUT_GEMINI_RE.search(norm):
        return ("gemini_takeout", "gemini", None)

    is_jsonl_member = base_low.endswith(".jsonl") or (
        base_low.endswith(".zst") and ".jsonl" in base_low
    )
    if is_jsonl_member:
        if base_low.startswith(("mcp_", "stats", "telemetry", "metrics", "audit", "debug", "tokensgenerated")):
            return None
        harness_hint = _infer_harness_from_member_path(norm, archive_name)
        uid_hint = _extract_uid_hint(norm, "jsonl")
        # Require either a recognized LLM harness path, a UUID/agent stem, or a sessions directory.
        low = f"/{norm.lower()}"
        if harness_hint is None and uid_hint is None and "/sessions/" not in low and "/projects/" not in low:
            return None
        return ("jsonl", harness_hint, uid_hint)

    if base_low.endswith(".json"):
        low = f"/{norm.lower()}"
        if ("/.hermes/sessions/" in low or "/hermes/sessions/" in low) and (
            HERMES_SESSION_RE.match(base) or UUID_RE.search(base)
        ):
            return ("hermes_json", "hermes", _extract_uid_hint(norm, "hermes_json"))

    return None


def _classify_archive_kind(
    archive_name: str,
    members: Sequence[ArchiveSessionMember],
    listing: ArchiveListing,
) -> str:
    if not listing.indexed:
        if listing.skipped_reason and "stream" in listing.skipped_reason.lower():
            return "uninspected_large_tar"
        return "unreadable_archive"
    if not members:
        return "not_llm_archive"
    low = archive_name.lower()
    kinds = {m.member_kind for m in members}
    harnesses = {m.harness_hint for m in members if m.harness_hint}
    if "export_json" in kinds and (kinds == {"export_json"} or len(members) <= 200):
        if "claude_ai" in harnesses or CLAUDE_EXPORT_ZIP_RE.search(low) or "claude" in low:
            return "claude_export"
        if "chatgpt" in harnesses or CHATGPT_EXPORT_ZIP_RE.search(low) or "chatgpt" in low or "openai" in low:
            return "chatgpt_export"
        return "chat_export"
    if "prsvtr" in low or "preserved" in low:
        return "preservator_backup"
    if harnesses == {"hermes"} or ".hermes" in low:
        return "hermes_archive"
    if harnesses == {"openclaw"} or "openclaw" in low:
        return "openclaw_archive"
    return "session_bundle"


def inspect_session_archive(
    archive_path: str | Path,
    *,
    existing_uids: set[str] | None = None,
    since_dt: datetime | None = None,
    max_members: int = DEFAULT_MAX_MEMBERS,
    max_nested_depth: int = 1,
    max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
) -> SessionArchiveReport:
    """Inspect a local archive without extraction and summarize its LLM session members vs `d26`."""
    p = Path(archive_path)
    fmt = detect_archive_format(p.name) or "unknown"
    st = p.stat()
    arc_mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC)
    listing = list_archive(
        p,
        max_nested_depth=max_nested_depth,
        max_members=max_members,
        max_stream_bytes=max_stream_bytes,
    )

    session_members: list[ArchiveSessionMember] = []
    by_kind: dict[str, int] = defaultdict(int)
    by_harness: dict[str, int] = defaultdict(int)
    uids_seen: set[str] = set()
    in_window = 0
    span_start: datetime | None = None
    span_end: datetime | None = None

    for m in listing.members:
        if m.is_dir or m.size <= 0:
            continue
        classified = classify_archive_member(m.member_path, archive_name=p.name)
        if classified is None:
            continue
        mkind, h_hint, u_hint = classified
        mod_at = m.modified_at
        if mod_at is not None and mod_at.tzinfo is None:
            mod_at = mod_at.replace(tzinfo=UTC)
        if mod_at is not None:
            span_start = mod_at if span_start is None else min(span_start, mod_at)
            span_end = mod_at if span_end is None else max(span_end, mod_at)
        if since_dt is None or (mod_at is not None and mod_at >= since_dt) or (mod_at is None and arc_mtime >= since_dt):
            in_window += 1
        by_kind[mkind] += 1
        by_harness[h_hint or "sniff"] += 1
        if u_hint:
            uids_seen.add(u_hint.lower())
        session_members.append(
            ArchiveSessionMember(
                member_path=m.member_path,
                member_kind=mkind,
                harness_hint=h_hint,
                uid_hint=u_hint,
                size=int(m.size),
                modified_at=mod_at,
                enclosing_archive_path=m.enclosing_archive_path,
                depth=m.depth,
                encrypted=m.encrypted,
            )
        )

    existing_low = {u.lower() for u in existing_uids} if existing_uids else set()
    already_in = sum(1 for u in uids_seen if u in existing_low)
    missing_from = len(uids_seen) - already_in
    classification = _classify_archive_kind(p.name, session_members, listing)

    return SessionArchiveReport(
        archive_path=str(p),
        archive_format=listing.archive_format or fmt,
        archive_size=int(st.st_size),
        modified_at=arc_mtime,
        classification=classification,
        indexed=listing.indexed,
        total_members=listing.files_count,
        session_members=tuple(session_members),
        by_kind=dict(sorted(by_kind.items())),
        by_harness=dict(sorted(by_harness.items())),
        unique_uid_hints=len(uids_seen),
        already_in_d26=already_in,
        missing_from_d26=missing_from,
        in_since_window=in_window,
        span_start=span_start,
        span_end=span_end,
        truncated=listing.truncated,
        skipped_reason=listing.skipped_reason,
        error=listing.error,
    )


def default_archive_stage_root() -> Path:
    """Temporary staging directory under `C:\\.cache` (Windows) or `~/.cache` (POSIX)."""
    if os.name == "nt":
        return Path(r"C:\.cache\sessions-archive-stage")
    return Path.home() / ".cache" / "sessions-archive-stage"


def find_rar_extractor() -> tuple[str, str] | None:
    """Locate a RAR extraction binary on this host (`unrar`, `bsdtar`, `7z`, or `unrar-free`)."""
    candidates: list[tuple[str, str]] = []
    if os.name == "nt":
        for win_path in (
            r"C:\Program Files\WinRAR\UnRAR.exe",
            r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
        ):
            if os.path.isfile(win_path):
                candidates.append(("unrar", win_path))
        for win_7z in (
            r"C:\Program Files\7-Zip\7z.exe",
            r"C:\Program Files (x86)\7-Zip\7z.exe",
        ):
            if os.path.isfile(win_7z):
                candidates.append(("7z", win_7z))
    for kind, exe in (
        ("unrar", "unrar"),
        ("bsdtar", "bsdtar"),
        ("7z", "7z"),
        ("7z", "7zz"),
        ("unrar-free", "unrar-free"),
    ):
        found = shutil.which(exe)
        if found:
            candidates.append((kind, found))
    return candidates[0] if candidates else None


def _safe_dest_path(dest_dir: Path, member_path: str) -> Path:
    norm = posixpath.normpath(member_path.replace("\\", "/")).lstrip("/")
    if norm.startswith("..") or "/../" in f"/{norm}/":
        raise ValueError(f"unsafe archive member path: {member_path!r}")
    out = dest_dir / Path(*[seg for seg in norm.split("/") if seg and seg != "."])
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def extract_archive_members(
    archive_path: str | Path,
    member_paths: Sequence[str],
    dest_dir: Path,
) -> dict[str, Path]:
    """Selectively extract ONLY the requested `member_paths` from `.zip`, `.tar*`, or `.rar` into `dest_dir`."""
    p = Path(archive_path)
    fmt = detect_archive_format(p.name)
    if fmt is None:
        raise ValueError(f"unsupported archive format: {p}")
    wanted = [m.replace("\\", "/").lstrip("/") for m in member_paths if m]
    if not wanted:
        return {}
    wanted_set = set(wanted)
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted: dict[str, Path] = {}

    if fmt == "zip":
        with zipfile.ZipFile(p, "r") as zf:
            by_norm = {info.filename.replace("\\", "/").lstrip("/"): info for info in zf.infolist() if not info.is_dir()}
            for mp in wanted:
                info = by_norm.get(mp)
                if info is None:
                    continue
                target = _safe_dest_path(dest_dir, mp)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                extracted[mp] = target
        return extracted

    if fmt in ("tar", "tar_gz", "tar_bz2", "tar_xz"):
        mode_map = {"tar": "r:", "tar_gz": "r:gz", "tar_bz2": "r:bz2", "tar_xz": "r:xz"}
        with tarfile.open(p, mode_map[fmt]) as tf:
            for ti in tf:
                if not ti.isfile():
                    continue
                norm = ti.name.replace("\\", "/").lstrip("./").lstrip("/")
                if norm not in wanted_set:
                    continue
                src = tf.extractfile(ti)
                if src is None:
                    continue
                target = _safe_dest_path(dest_dir, norm)
                with src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                extracted[norm] = target
                if len(extracted) >= len(wanted_set):
                    break
        return extracted

    if fmt == "rar":
        tool = find_rar_extractor()
        if tool is None:
            raise RuntimeError(
                f"Cannot extract RAR archive {p}: no RAR extractor found "
                "(install WinRAR/UnRAR on Windows, or libarchive-tools / 7zip / unrar on Linux)."
            )
        tool_kind, exe = tool
        list_file = dest_dir / "_extract_list.txt"
        # Write exact member paths (newline-delimited) to avoid command-line length overflow.
        # Windows WinRAR/UnRAR matches archive entries using backslash separators in @list files.
        list_entries = [m.replace("/", "\\") for m in wanted] if (tool_kind == "unrar" and os.name == "nt") else wanted
        list_file.write_text("\n".join(list_entries) + "\n", encoding="utf-8")
        out_root = dest_dir / "files"
        out_root.mkdir(parents=True, exist_ok=True)
        if tool_kind == "unrar":
            cmd = [exe, "x", "-o+", "-y", "-idq", str(p), f"@{list_file}", str(out_root) + os.sep]
        elif tool_kind == "bsdtar":
            cmd = [exe, "-xf", str(p), "-C", str(out_root), "-T", str(list_file)]
        elif tool_kind == "7z":
            cmd = [exe, "x", "-y", "-bd", f"-o{out_root}", str(p), f"@{list_file}"]
        else:
            # unrar-free supports full extract; avoid extracting huge unrelated files silently.
            raise RuntimeError(
                f"Cannot selectively extract RAR archive {p} with {exe}: "
                "install bsdtar (libarchive-tools), 7z (7zip), or unrar."
            )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:500]
            raise RuntimeError(f"{tool_kind} failed (exit {proc.returncode}) extracting {p.name}: {detail}")
        for mp in wanted:
            cand = out_root / Path(*[seg for seg in mp.split("/") if seg and seg != "."])
            if cand.is_file():
                extracted[mp] = cand
        return extracted

    raise ValueError(f"unsupported archive format {fmt!r} for {p}")


@contextmanager
def staged_archive_members(
    archive_path: str | Path,
    member_paths: Sequence[str],
    *,
    stage_root: Path | None = None,
) -> Iterator[dict[str, Path]]:
    """Context manager that selectively stages archive members into `C:\\.cache` / `~/.cache` and cleans up on exit."""
    root = stage_root or default_archive_stage_root()
    root.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="arc_", dir=str(root)))
    try:
        yield extract_archive_members(archive_path, member_paths, tmp_dir)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


_LA_ZONE = ZoneInfo("America/Los_Angeles")


def parse_cutoff_datetime(since: str | None) -> datetime | None:
    """Parse an ISO date or timestamp string (e.g. '2026-12-01') into an aware UTC datetime."""
    if not since or not str(since).strip() or str(since).strip().lower() in ("all", "none"):
        return None
    raw = str(since).strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return datetime.combine(date.fromisoformat(raw), time(), _LA_ZONE).astimezone(UTC)
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_LA_ZONE)
    return parsed.astimezone(UTC)


def _json_dumps(obj: Any) -> str:
    return json.dumps(strip_nul(obj), ensure_ascii=False)


def _no_nul(value: str | None) -> str | None:
    return value.replace("\x00", "") if value is not None else None


def _to_iso_utc(dt: datetime | None) -> str | None:
    vt = valid_session_time(dt)
    return vt.astimezone(UTC).isoformat() if vt is not None else None


def _to_span_str(start: datetime | None, end: datetime | None) -> str | None:
    s = valid_session_time(start)
    e = valid_session_time(end)
    if s is not None and e is not None:
        return Span(s, max(s, e)).to_tstzrange()
    if s is not None:
        return Span(ts=s).to_tstzrange()
    if e is not None:
        return Span(ts=e).to_tstzrange()
    return None


def _pg_url_for_host_db(connections_data: Mapping[str, Any], host: str, database: str) -> str:
    """Resolve a Postgres URI for `(host, database)` strictly from declared `connections.yaml`."""
    pg_servers = connections_data.get("postgres") or {}
    target_host = host.strip().lower()
    for server in pg_servers.values():
        if not isinstance(server, dict):
            continue
        if str(server.get("host") or "").strip().lower() != target_host:
            continue
        dbs = server.get("databases") or {}
        base_uri = (
            (dbs.get("d26") or {}).get("uri")
            or (dbs.get("postgres") or {}).get("uri")
            or next((d.get("uri") for d in dbs.values() if isinstance(d, dict) and d.get("uri")), None)
        )
        if not base_uri:
            raise KeyError(f"no Postgres URI configured for host {host!r} in connections.yaml")
        parsed = urlparse(str(base_uri))
        return urlunparse(parsed._replace(path="/" + database))
    raise KeyError(f"external table host {host!r} is not declared under postgres in connections.yaml")


def _file_uri_to_local_disk_path(uri: str, this_host: str) -> str | None:
    """Convert `file://<this_host>/<path>` to its local OS path string, or `None` if another host/scheme."""
    raw = unquote(str(uri or "").strip()).replace("\\", "/").rstrip("/")
    if not raw.lower().startswith("file://"):
        return None
    rest = raw[7:]
    h_part, _, tail = rest.partition("/")
    if h_part.strip().casefold() != this_host.casefold() or not tail:
        return None
    tail = re.sub(r"^([A-Za-z]:)/+", r"\1/", tail)
    if re.match(r"^[A-Za-z]:(?:/|$)", tail):
        return tail.rstrip("/")
    return "/" + tail.lstrip("/")


def _is_smb_mount_path(path_str: str) -> bool:
    low = str(path_str or "").replace("\\", "/").lower()
    return low.startswith(("//", "/mnt/s1", "/mnt/s9", "/volumes/s1", "/volumes/s9"))


def _build_archive_prefix_map(
    locations: Mapping[str, Any] | None = None,
    *,
    synced_rules: Sequence[tuple[str, str]] | None = None,
    this_host: str | None = None,
    allow_smb_mounts: bool = True,
) -> list[tuple[str, str]]:
    """Build `(uri_prefix_lower, local_root)` translation rules, preferring hydrated synced local copies on this host."""
    from .. import detect_os, glob as gppu_glob

    here = (this_host or socket.gethostname().split(".")[0]).casefold()
    local_pairs: list[tuple[str, str]] = []
    smb_pairs: list[tuple[str, str]] = []

    # 1. Synced location rules for this host (local-first: remote server URI -> local synced folder on this host)
    eff_synced: list[tuple[str, str]] = []
    if synced_rules is not None:
        eff_synced.extend(synced_rules)
    else:
        try:
            dag = gppu_glob("dagster") or {}
        except Exception:
            dag = {}
        fs_node = dag.get("fs") if isinstance(dag, Mapping) else None
        if isinstance(fs_node, Mapping):
            for entry in fs_node.get("local_roots") or ():
                if isinstance(entry, Mapping) and entry.get("uri") and entry.get("synced_to_uri"):
                    eff_synced.append((str(entry["uri"]).rstrip("/"), str(entry["synced_to_uri"]).rstrip("/")))
            for entry in fs_node.get("synced_locations") or ():
                if isinstance(entry, Mapping) and entry.get("local_uri") and entry.get("remote_uri"):
                    eff_synced.append((str(entry["local_uri"]).rstrip("/"), str(entry["remote_uri"]).rstrip("/")))
            sd_node = fs_node.get("synology_drive")
            if isinstance(sd_node, Mapping):
                for entry in sd_node.get("synced_locations") or ():
                    if isinstance(entry, Mapping) and entry.get("local_uri") and entry.get("remote_uri"):
                        eff_synced.append((str(entry["local_uri"]).rstrip("/"), str(entry["remote_uri"]).rstrip("/")))

    for local_u, remote_u in eff_synced:
        local_disk = _file_uri_to_local_disk_path(local_u, here)
        if not local_disk or _is_smb_mount_path(local_disk):
            continue
        rem_clean = str(remote_u).rstrip("/")
        if rem_clean:
            local_pairs.append((rem_clean.lower(), local_disk))
            # Also accept short hostname alias smb://s1/<share> for smb://s1.karel.in/<share>
            if rem_clean.lower().startswith("smb://s1.karel.in/"):
                local_pairs.append(("smb://s1/" + rem_clean[len("smb://s1.karel.in/"):].lower(), local_disk))

    # 2. Declared locations.yaml mappings
    if locations is None:
        locations = gppu_glob("locations") or {}
    platform = detect_os().value
    target_key = f"local/{platform}"
    for loc in locations.values():
        if not isinstance(loc, dict):
            continue
        local_root = loc.get(target_key)
        if not local_root or str(local_root).startswith("~"):
            continue
        dst = str(local_root).replace("\\", "/").rstrip("/")
        is_smb = _is_smb_mount_path(dst)
        if is_smb and not allow_smb_mounts:
            continue
        bucket = smb_pairs if is_smb else local_pairs
        for k, v in loc.items():
            if not isinstance(v, str) or not v.strip() or v.startswith("~"):
                continue
            if k.startswith("local/") or k.startswith("ssh/"):
                bucket.append((v.replace("\\", "/").rstrip("/").lower(), dst))
        smb = loc.get("smb/s1")
        if isinstance(smb, str) and smb.strip():
            share = smb.strip().strip("/")
            bucket.append((f"smb://s1.karel.in/{share}".lower(), dst))
            bucket.append((f"smb://s1/{share}".lower(), dst))
            bucket.append((f"//s1.karel.in/{share}".lower(), dst))
            bucket.append((f"//s1/{share}".lower(), dst))
            bucket.append((f"/mnt/s1/{share}".lower(), dst))

    if allow_smb_mounts and platform == "linux":
        mnt_s1 = Path("/mnt/S1")
        if mnt_s1.is_dir():
            for child in mnt_s1.iterdir():
                if child.is_dir():
                    smb_pairs.append((f"smb://s1.karel.in/{child.name}".lower(), child.as_posix()))
                    smb_pairs.append((f"smb://s1/{child.name}".lower(), child.as_posix()))

    # Always prefer hydrated local copies ahead of SMB mounts, longest prefix first within each tier.
    local_pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    smb_pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return local_pairs + smb_pairs


def normalize_archive_uri(raw_uri: str) -> tuple[str, str | None]:
    """Normalize FileIndexer archive URIs (`file://Host/Host/D://...`, `smb://...`, local paths) -> `(canonical_uri, host)`."""
    text = unquote(str(raw_uri or "").strip()).replace("\\", "/")
    if not text:
        return "", None
    low = text.lower()
    if low.startswith("file:///"):
        rest = text[8:]
        rest = re.sub(r"^([A-Za-z]:)/+", r"\1/", rest)
        host = socket.gethostname().split(".")[0].casefold()
        return f"file://{host}/{rest}", host
    if low.startswith("file://"):
        rest = text[7:]
        host_part, _, tail = rest.partition("/")
        host = host_part.strip().casefold() or None
        # Collapse legacy doubled host prefix (`file://Alex-PC/Alex-PC/D:/...`)
        parts = tail.split("/", 1)
        if host and len(parts) == 2 and parts[0].strip().casefold() == host:
            tail = parts[1]
        tail = re.sub(r"^([A-Za-z]:)/+", r"\1/", tail)
        return (f"file://{host}/{tail}" if host else f"file:///{tail}"), host
    if low.startswith(("smb://", "m365://", "fh://")):
        parsed = urlparse(text)
        host = (parsed.hostname or "").casefold() or None
        clean_path = re.sub(r"/+", "/", parsed.path)
        return f"{parsed.scheme.lower()}://{host or ''}{clean_path}", host
    if re.match(r"^[A-Za-z]:/", text):
        host = socket.gethostname().split(".")[0].casefold()
        clean = re.sub(r"^([A-Za-z]:)/+", r"\1/", text)
        return f"file://{host}/{clean}", host
    if text.startswith("/"):
        host = socket.gethostname().split(".")[0].casefold()
        return f"file://{host}/{text.lstrip('/')}", host
    return text, None


def resolve_archive_uri_to_local_path(
    raw_uri: str,
    prefix_map: Sequence[tuple[str, str]],
    *,
    this_host: str | None = None,
) -> Path | None:
    """Resolve an archive URI or path to a hydrated local `Path` on the current host, or `None` if remote/offline."""
    if not raw_uri:
        return None
    direct = Path(raw_uri)
    if direct.is_file() and not is_offline_placeholder(direct):
        return direct

    canon, host = normalize_archive_uri(raw_uri)
    low = canon.lower()
    for pref, dst_root in prefix_map:
        if low == pref:
            cand = Path(dst_root)
            return cand if (cand.is_file() and not is_offline_placeholder(cand)) else None
        if low.startswith(pref + "/"):
            cand = Path(dst_root) / canon[len(pref) + 1 :]
            if cand.is_file() and not is_offline_placeholder(cand):
                return cand

    here = (this_host or socket.gethostname().split(".")[0]).casefold()
    if canon.lower().startswith("file://"):
        rest = canon[7:]
        h_part, _, tail = rest.partition("/")
        if h_part.casefold() == here:
            if re.match(r"^[A-Za-z]:/", tail):
                cand = Path(tail)
                if cand.is_file() and not is_offline_placeholder(cand):
                    return cand
            else:
                cand = Path("/" + tail.lstrip("/"))
                if cand.is_file() and not is_offline_placeholder(cand):
                    return cand
        # Also test prefix map against the raw tail path (e.g., D:/SD.agents -> /mnt/S1/SD.agents on Linux)
        tail_low = tail.lower()
        for pref, dst_root in prefix_map:
            if tail_low.startswith(pref + "/"):
                cand = Path(dst_root) / tail[len(pref) + 1 :]
                if cand.is_file() and not is_offline_placeholder(cand):
                    return cand
    return None


def discover_fileindexer_archive_candidates(
    d26_pg_url: str,
    connections_data: Mapping[str, Any],
    *,
    since: str | None = None,
    inspect_local: bool = True,
    max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
    max_members: int = DEFAULT_MAX_MEMBERS,
    extra_roots: Sequence[str | Path] = (),
    include_gppufs_sidecars: bool = True,
    locations: Mapping[str, Any] | None = None,
    log=print,
) -> dict[str, Any]:
    """Find LLM log archive candidates via FileIndexer (`d26.fs`, `files` DB, `everything` DB, and local gppufs sidecars).

    Zero extraction: inspects accessible archives on this host using `inspect_session_archive` and compares
    their session UIDs against live `d26.sessions.sessions` to highlight archives with missing sessions.
    """
    import psycopg2

    since_dt = parse_cutoff_datetime(since)
    prefix_map = _build_archive_prefix_map(locations)
    this_host = socket.gethostname().split(".")[0].casefold()

    # Keyed by canonical lower URI so identical archives across FileIndexer tables merge cleanly.
    raw_cands: dict[str, dict[str, Any]] = {}

    def _register(
        raw_uri: str,
        *,
        source: str,
        size: int | None = None,
        modified_at: datetime | None = None,
        indexed_member_hits: int = 0,
        indexed_sample_member: str | None = None,
        force_keep: bool = False,
    ) -> None:
        canon, host = normalize_archive_uri(raw_uri)
        if not canon:
            return
        if not force_keep and indexed_member_hits <= 0 and not is_probable_llm_archive_uri(canon):
            return
        fmt = detect_archive_format(canon)
        if fmt is None:
            return
        key = canon.casefold()
        entry = raw_cands.get(key)
        if entry is None:
            raw_cands[key] = {
                "uri": canon,
                "host": host,
                "archive_format": fmt,
                "size": int(size) if size is not None else None,
                "modified_at": modified_at,
                "discovery_sources": [source],
                "indexed_member_hits": int(indexed_member_hits),
                "indexed_sample_member": indexed_sample_member,
            }
        else:
            if source not in entry["discovery_sources"]:
                entry["discovery_sources"].append(source)
            if entry["size"] is None and size is not None:
                entry["size"] = int(size)
            if modified_at is not None and (entry["modified_at"] is None or modified_at > entry["modified_at"]):
                entry["modified_at"] = modified_at
            entry["indexed_member_hits"] = max(entry["indexed_member_hits"], int(indexed_member_hits))
            if not entry["indexed_sample_member"] and indexed_sample_member:
                entry["indexed_sample_member"] = indexed_sample_member

    existing_uids: set[str] = set()
    ext_dbs: dict[str, str] = {}

    with psycopg2.connect(d26_pg_url) as dcon:
        with dcon.cursor() as cur:
            # Load existing d26 session UIDs once for missing-vs-imported coverage comparison.
            cur.execute(
                """
                SELECT lower(meta->>'uid')
                FROM ONLY sessions.sessions
                WHERE meta->>'uid' IS NOT NULL AND (coalesce(flags, 0) & %s) = 0
                """,
                (int(Flags.DELETED),),
            )
            existing_uids = {str(r[0]) for r in cur.fetchall() if r[0]}

            # Source 1: D26 FileIndexer (`d26.fs.files` archives + indexed archive members)
            cur.execute("SELECT to_regclass('fs.files') IS NOT NULL")
            if cur.fetchone()[0]:
                cur.execute(
                    """
                    WITH member_hits AS (
                        SELECT
                            data->>'archive_uri' AS archive_uri,
                            count(*) AS hit_cnt,
                            min(coalesce(data->>'member_path', title)) AS sample_member
                        FROM ONLY fs.files
                        WHERE (coalesce(flags, 0) & %s) = 0
                          AND coalesce((data->>'is_archive_member')::boolean, false)
                          AND (
                              lower(coalesce(data->>'member_path', title, '')) LIKE '%.jsonl'
                              OR lower(coalesce(data->>'member_path', title, '')) ~ '(^|/)conversations(-[0-9]+)?\\.json$'
                              OR lower(coalesce(data->>'member_path', title, '')) ~ '/\\.hermes/sessions/.*\\.json$'
                          )
                        GROUP BY 1
                    )
                    SELECT
                        coalesce(f.meta->>'uri', mh.archive_uri) AS uri,
                        (f.data->>'size')::bigint AS sz,
                        f.data->>'modified_at' AS mod_at,
                        coalesce(mh.hit_cnt, 0) AS hit_cnt,
                        mh.sample_member
                    FROM ONLY fs.files f
                    FULL OUTER JOIN member_hits mh
                        ON lower(rtrim(f.meta->>'uri', '/')) = lower(rtrim(mh.archive_uri, '/'))
                    WHERE (f.id IS NULL OR (coalesce(f.flags, 0) & %s) = 0)
                      AND (
                        mh.archive_uri IS NOT NULL
                        OR f.type = 'archive'
                        OR coalesce((f.data->>'is_archive')::boolean, false)
                    )
                    """,
                    (int(Flags.DELETED), int(Flags.DELETED)),
                )
                for uri, sz, mod_at, hit_cnt, sample_m in cur.fetchall():
                    if not uri:
                        continue
                    mod_dt = None
                    if mod_at:
                        try:
                            mod_dt = datetime.fromisoformat(str(mod_at).replace("Z", "+00:00"))
                        except ValueError:
                            mod_dt = None
                    _register(
                        str(uri),
                        source="d26_fs",
                        size=int(sz) if sz is not None else None,
                        modified_at=mod_dt,
                        indexed_member_hits=int(hit_cnt or 0),
                        indexed_sample_member=str(sample_m) if sample_m else None,
                    )

            # Discover external FileIndexer databases dynamically via `d26.ld.external_tables`.
            cur.execute("SELECT to_regclass('ld.external_tables') IS NOT NULL")
            if cur.fetchone()[0]:
                cur.execute(
                    """
                    SELECT DISTINCT host, database, schema, table_name
                    FROM ld.external_tables
                    WHERE engine = 'postgres'
                      AND NOT is_empty
                      AND host IS NOT NULL
                      AND (
                          (database = 'files' AND schema = 'public' AND table_name = 'file_indexer_file_uris')
                          OR (database = 'everything' AND schema = 'fact' AND table_name = 'record')
                      )
                    """
                )
                for host, db, sch, tbl in cur.fetchall():
                    try:
                        ext_dbs[f"{db}.{sch}.{tbl}"] = _pg_url_for_host_db(connections_data, str(host), str(db))
                    except KeyError:
                        continue

    # Source 2: FileIndexer DB (`files.public.file_indexer_file_uris`)
    if "files.public.file_indexer_file_uris" in ext_dbs:
        with psycopg2.connect(ext_dbs["files.public.file_indexer_file_uris"]) as fcon:
            with fcon.cursor() as fcur:
                fcur.execute(
                    """
                    SELECT uri, file_size, filesystem_modified_at
                    FROM public.file_indexer_file_uris
                    WHERE lower(uri) ~ '\\.(zip|rar|tar|tgz|tar\\.gz|tar\\.bz2|tar\\.xz)$'
                      AND (
                          lower(uri) ~ '(claude|codex|chatgpt|openai|anthropic|gemini|openclaw|hermes|antigravity|llm|session|prsvtr|preserv|takeout|dotclaude|dotcodex|sd\\.agents|jsonl)'
                          OR lower(uri) ~ '[0-9a-f]{32,64}-20[0-9]{2}-[0-9]{2}-[0-9]{2}-'
                          OR lower(uri) ~ 'data-(20[0-9]{2}-[0-9]{2}-[0-9]{2}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
                      )
                    """
                )
                for uri, fsize, fmtime in fcur.fetchall():
                    _register(
                        str(uri),
                        source="files_db",
                        size=int(fsize) if fsize is not None else None,
                        modified_at=fmtime,
                    )

    # Source 3: FileIndexer Everything catalog (`everything.fact.record`)
    if "everything.fact.record" in ext_dbs:
        with psycopg2.connect(ext_dbs["everything.fact.record"]) as econ:
            with econ.cursor() as ecur:
                ecur.execute(
                    """
                    SELECT uri, size, modified_at,
                           metadata->'file_indexer'->'record'->'data'->'external_data'->>'kind' AS ext_kind
                    FROM fact.record
                    WHERE gone_at IS NULL
                      AND (
                          (
                              lower(coalesce(extension, '')) IN ('zip', 'rar', 'tar', 'tgz', 'gz', 'bz2', 'xz')
                              AND (
                                  lower(uri) ~ '(claude|codex|chatgpt|openai|anthropic|gemini|openclaw|hermes|antigravity|llm|session|prsvtr|preserv|takeout|dotclaude|dotcodex|sd\\.agents|jsonl)'
                                  OR lower(uri) ~ '[0-9a-f]{32,64}-20[0-9]{2}-[0-9]{2}-[0-9]{2}-'
                                  OR lower(uri) ~ 'data-(20[0-9]{2}-[0-9]{2}-[0-9]{2}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
                              )
                          )
                          OR metadata->'file_indexer'->'record'->'data'->'external_data'->>'kind' IN ('llm_log_archive', 'session_archive')
                      )
                    """
                )
                for uri, fsize, fmtime, ext_kind in ecur.fetchall():
                    _register(
                        str(uri),
                        source="everything_db",
                        size=int(fsize) if fsize is not None else None,
                        modified_at=fmtime,
                        force_keep=(ext_kind in ("llm_log_archive", "session_archive")),
                    )

    # Source 4: Optional local gppufs sidecars & explicit extra roots
    sidecar_roots: list[Path] = [Path(r) for r in extra_roots]
    if include_gppufs_sidecars and os.name == "nt":
        relog_sidecar = Path(r"D:\[RELOG]\.[RELOG].gppufs.sqlite")
        if relog_sidecar.is_file():
            try:
                for row in read_gppufs_sidecar(relog_sidecar):
                    rname = str(row.get("name") or "")
                    if rname and is_probable_llm_archive_uri(rname):
                        full_p = Path(r"D:\[RELOG]") / rname.lstrip("/\\") if not re.match(r"^[A-Za-z]:", rname) else Path(rname)
                        if full_p.is_file():
                            st = full_p.stat()
                            _register(
                                str(full_p),
                                source="gppufs_sidecar",
                                size=int(st.st_size),
                                modified_at=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                            )
            except Exception as exc:
                log(f"gppufs sidecar read warning ({relog_sidecar}): {exc}")

    for root in sidecar_roots:
        if root.is_file() and detect_archive_format(root.name):
            st = root.stat()
            _register(
                str(root),
                source="extra_root",
                size=int(st.st_size),
                modified_at=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                force_keep=True,
            )
        elif root.is_dir():
            for fp in root.rglob("*"):
                if fp.is_file() and detect_archive_format(fp.name) and is_probable_llm_archive_uri(str(fp)):
                    st = fp.stat()
                    _register(
                        str(fp),
                        source="extra_root",
                        size=int(st.st_size),
                        modified_at=datetime.fromtimestamp(st.st_mtime, tz=UTC),
                    )

    # Deduplicate by resolved physical path when multiple host aliases point to the same local file.
    candidates_out: list[dict[str, Any]] = []
    seen_local_real: dict[str, dict[str, Any]] = {}
    all_missing_uids: set[str] = set()
    dropped_non_llm = 0

    for entry in raw_cands.values():
        local_p = resolve_archive_uri_to_local_path(entry["uri"], prefix_map, this_host=this_host)
        if local_p is not None:
            real_k = os.path.normcase(str(local_p.resolve()))
            if real_k in seen_local_real:
                prev = seen_local_real[real_k]
                for src in entry["discovery_sources"]:
                    if src not in prev["discovery_sources"]:
                        prev["discovery_sources"].append(src)
                continue

        rec: dict[str, Any] = {
            "uri": entry["uri"],
            "host": entry["host"],
            "local_path": str(local_p) if local_p else None,
            "accessible_here": local_p is not None,
            "archive_format": entry["archive_format"],
            "archive_size": entry["size"],
            "modified_at": entry["modified_at"].isoformat() if isinstance(entry["modified_at"], datetime) else None,
            "discovery_sources": list(entry["discovery_sources"]),
            "indexed_member_hits": entry["indexed_member_hits"],
            "classification": "remote_uninspected" if local_p is None else "uninspected",
            "session_members_count": entry["indexed_member_hits"],
            "by_kind": {},
            "by_harness": {},
            "unique_uid_hints": 0,
            "already_in_d26": 0,
            "missing_from_d26": 0,
            "in_since_window": 0,
            "span_start": None,
            "span_end": None,
            "skipped_reason": None,
            "error": None,
            "duplicate_of": None,
        }

        if local_p is not None and inspect_local:
            try:
                rep = inspect_session_archive(
                    local_p,
                    existing_uids=existing_uids,
                    since_dt=since_dt,
                    max_members=max_members,
                    max_stream_bytes=max_stream_bytes,
                )
            except Exception as exc:
                rec["classification"] = "unreadable_archive"
                rec["error"] = str(exc)
            else:
                if rep.classification == "not_llm_archive" and entry["indexed_member_hits"] <= 0:
                    dropped_non_llm += 1
                    continue
                for m in rep.session_members:
                    if m.uid_hint and m.uid_hint.lower() not in existing_uids:
                        all_missing_uids.add(m.uid_hint.lower())
                rec.update(rep.to_summary_dict())
                rec["uri"] = entry["uri"]
                rec["host"] = entry["host"]
                rec["local_path"] = str(local_p)
                rec["accessible_here"] = True
                rec["discovery_sources"] = list(entry["discovery_sources"])
                rec["indexed_member_hits"] = entry["indexed_member_hits"]
                rec["duplicate_of"] = None

        if local_p is not None:
            seen_local_real[os.path.normcase(str(local_p.resolve()))] = rec
        candidates_out.append(rec)

    candidates_out.sort(
        key=lambda c: (
            not c["accessible_here"],
            -(int(c.get("missing_from_d26") or 0)),
            -(int((c.get("by_kind") or {}).get("export_json", 0))),
            -(int(c.get("session_members_count") or 0)),
            -(int(c.get("archive_size") or 0)),
            c["uri"],
        )
    )

    # Mark exact duplicate archive copies at distinct paths (same basename + byte size).
    seen_copy_sig: dict[tuple[str, int], str] = {}
    duplicate_copies = 0
    for c in candidates_out:
        sz = c.get("archive_size")
        base = posixpath.basename(str(c["uri"]).replace("\\", "/")).lower()
        if base and sz and int(sz) > 0:
            sig = (base, int(sz))
            if sig in seen_copy_sig:
                c["duplicate_of"] = seen_copy_sig[sig]
                duplicate_copies += 1
            else:
                seen_copy_sig[sig] = c["uri"]

    accessible_cnt = sum(1 for c in candidates_out if c["accessible_here"])
    total_missing = sum(int(c.get("missing_from_d26") or 0) for c in candidates_out if not c.get("duplicate_of"))
    total_members = sum(int(c.get("session_members_count") or 0) for c in candidates_out if not c.get("duplicate_of"))
    summary = {
        "host": this_host,
        "since": since or "all",
        "d26_existing_sessions": len(existing_uids),
        "candidates_total": len(candidates_out),
        "candidates_accessible": accessible_cnt,
        "candidates_remote": len(candidates_out) - accessible_cnt,
        "duplicate_archive_copies": duplicate_copies,
        "dropped_non_llm": dropped_non_llm,
        "session_members_total": total_members,
        "missing_uids_total": total_missing,
        "unique_missing_uids": len(all_missing_uids),
        "catalogs_queried": sorted({"d26_fs", *ext_dbs.keys()}),
        "candidates": candidates_out,
    }
    log(
        f"FileIndexer LLM archive candidates ({this_host}): total={len(candidates_out)} "
        f"(accessible={accessible_cnt}, remote={len(candidates_out) - accessible_cnt}, "
        f"dup_copies={duplicate_copies}, members={total_members}, "
        f"unique_missing_uids={len(all_missing_uids)}, dropped_non_llm={dropped_non_llm})"
    )
    return summary


def parse_hermes_session_json(path: Path) -> dict[str, Any] | None:
    """Parse one Hermes `.hermes/sessions/session_*.json` file into normalized session + messages dicts."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    uid_raw = str(raw.get("session_id") or raw.get("id") or path.stem).strip()
    if not uid_raw:
        return None
    raw_msgs = raw.get("messages") or raw.get("history") or []
    if not isinstance(raw_msgs, list):
        raw_msgs = []
    times: list[datetime] = []
    for k in ("session_start", "started_at", "created_at", "last_updated", "updated_at", "ended_at"):
        val = raw.get(k)
        if isinstance(val, str) and val.strip():
            try:
                dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                vt = valid_session_time(dt)
                if vt is not None:
                    times.append(vt)
            except ValueError:
                pass
    msgs_out: list[dict[str, Any]] = []
    first_user = ""
    for idx, m in enumerate(raw_msgs, 1):
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "unknown").strip().lower()
        mkind = "user" if role in ("user", "human") else ("assistant" if role in ("assistant", "model") else role)
        content = m.get("content")
        if isinstance(content, list):
            text_s = "\n".join(str(b.get("text", "") if isinstance(b, dict) else b) for b in content if b)
        else:
            text_s = str(content or "")
        if mkind == "user" and not first_user and text_s.strip():
            first_user = first_line(text_s)
        mts = None
        if isinstance(m.get("timestamp"), str):
            try:
                dt = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                mts = valid_session_time(dt)
                if mts is not None:
                    times.append(mts)
            except ValueError:
                pass
        msgs_out.append({
            "uid": str(uuid5(NAMESPACE, f"hermes/{uid_raw}/{idx}")),
            "line_no": idx,
            "kind": mkind,
            "name": _no_nul(first_line(text_s) or mkind),
            "ts": mts,
            "data": m,
        })
    title = _no_nul(str(raw.get("title") or "").strip() or first_user or uid_raw)
    models = [str(raw["model"])] if raw.get("model") else []
    return {
        "harness": "hermes",
        "uid": uid_raw,
        "title": title,
        "topic": _no_nul(first_user or title),
        "cwd": str(raw.get("cwd") or raw.get("working_dir") or "").strip() or None,
        "models": models,
        "span_start": min(times) if times else None,
        "span_end": max(times) if times else None,
        "messages": msgs_out,
    }


def backfill_archive_to_d26(
    archive_path_or_uri: str | Path,
    d26_pg_url: str,
    *,
    since: str | None = None,
    dry_run: bool = False,
    max_members: int = 0,
    batch_size: int = 200,
    archive_uri: str | None = None,
    locations: Mapping[str, Any] | None = None,
    stage_root: Path | None = None,
    pg_conn: Any = None,
    log=print,
) -> dict[str, Any]:
    """Backfill an LLM log archive (`.zip`, `.rar`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tar.xz`) into `d26.sessions`.

    Uses `gppu.sessions.archives` selective extraction into `C:\\.cache` / `~/.cache`, parses members with the
    exact same `parse_session_file` and `ExportHandler` used by Dagster26 and `sessions-clean`, merges
    provenance via `reconstruct_session`, and is 100% idempotent across repeated runs.
    """
    import psycopg2
    from psycopg2.extras import execute_values

    prefix_map = _build_archive_prefix_map(locations)
    local_path = resolve_archive_uri_to_local_path(str(archive_path_or_uri), prefix_map)
    if local_path is None or not local_path.is_file():
        raise FileNotFoundError(f"Archive is not accessible on this host: {archive_path_or_uri}")

    eff_uri, _ = normalize_archive_uri(archive_uri or str(local_path))
    since_dt = parse_cutoff_datetime(since)

    existing_sql = """
        SELECT id::text, meta->>'harness', meta->>'uid', flags, data, meta,
               status, lower(span), upper(span), parent_id::text
        FROM ONLY sessions.sessions
        WHERE meta->>'uid' IS NOT NULL
    """
    if pg_conn is not None:
        with pg_conn.cursor() as cur:
            cur.execute(existing_sql)
            existing_rows = cur.fetchall()
    else:
        with psycopg2.connect(d26_pg_url) as con:
            with con.cursor() as cur:
                cur.execute(existing_sql)
                existing_rows = cur.fetchall()

    by_key: dict[tuple[str, str], tuple[Any, ...]] = {}
    by_uid: dict[str, tuple[Any, ...]] = {}
    existing_uids: set[str] = set()
    ingested_archive_members: dict[str, int] = {}
    for row in existing_rows:
        sid, h, u, fl, dt, mt, st, lo, hi, pid = row
        hn = normalize_harness(h) or str(h or "")
        un = str(u)
        existing_uids.add(un.lower())
        by_key[(hn, un)] = row
        if un.lower() not in by_uid:
            by_uid[un.lower()] = row
        files_map = (mt or {}).get("files") if isinstance(mt, dict) else None
        if isinstance(files_map, dict):
            for fkey, fmeta in files_map.items():
                if "!" in str(fkey) and isinstance(fmeta, dict):
                    ingested_archive_members[str(fkey).casefold()] = int(fmeta.get("file_size") or 0)

    # Zero-extraction full member inspection (max_stream_bytes=0 so large targeted .tar.gz works cleanly).
    report = inspect_session_archive(
        local_path,
        existing_uids=existing_uids,
        since_dt=since_dt,
        max_members=max(DEFAULT_MAX_MEMBERS, max_members or 0),
        max_stream_bytes=0,
    )
    if not report.indexed:
        raise RuntimeError(f"Failed to list archive {local_path}: {report.error or report.skipped_reason}")

    eligible: list[ArchiveSessionMember] = []
    skipped_cutoff = 0
    skipped_already_ingested = 0
    for m in report.session_members:
        if m.encrypted:
            continue
        if since_dt is not None:
            m_dt = m.modified_at or report.modified_at
            if m_dt is not None and m_dt < since_dt and m.member_kind != "export_json":
                skipped_cutoff += 1
                continue
        member_key = f"{eff_uri}!{m.member_path}"
        prev_sz = ingested_archive_members.get(member_key.casefold())
        if prev_sz is not None and prev_sz == m.size:
            skipped_already_ingested += 1
            continue
        eligible.append(m)
        if max_members > 0 and len(eligible) >= max_members:
            break

    summary: dict[str, Any] = {
        "archive_uri": eff_uri,
        "local_path": str(local_path),
        "archive_format": report.archive_format,
        "classification": report.classification,
        "since": since or "all",
        "dry_run": dry_run,
        "members_total": len(report.session_members),
        "members_selected": len(eligible),
        "members_skipped_cutoff": skipped_cutoff,
        "members_skipped_existing": skipped_already_ingested,
        "members_extracted": 0,
        "sessions_inserted": 0,
        "sessions_updated": 0,
        "messages_inserted": 0,
        "missing_uids_estimate": report.missing_from_d26,
        "already_in_d26_estimate": report.already_in_d26,
        "by_harness": dict(report.by_harness),
        "errors": [],
    }
    if dry_run or not eligible:
        log(
            f"archive backfill {'DRY-RUN' if dry_run else 'NO-OP'} {local_path.name}: "
            f"selected={len(eligible)}/{len(report.session_members)} "
            f"(skipped_existing={skipped_already_ingested}, skipped_cutoff={skipped_cutoff}, "
            f"missing_uids={report.missing_from_d26})"
        )
        return summary

    now_iso = datetime.now(UTC).isoformat()
    arc_label = f"archive/{local_path.name}"
    touched_session_ids: set[str] = set()
    by_harness_ingested: dict[str, int] = defaultdict(int)

    owns_conn = pg_conn is None
    pg = psycopg2.connect(d26_pg_url) if owns_conn else pg_conn
    try:
        # Process in bounded batches so staging disk footprint in C:\.cache stays small even on huge archives.
        for start_i in range(0, len(eligible), max(1, batch_size)):
            chunk = eligible[start_i : start_i + max(1, batch_size)]
            wanted_paths = [m.member_path for m in chunk]
            with staged_archive_members(local_path, wanted_paths, stage_root=stage_root) as staged:
                summary["members_extracted"] += len(staged)
                session_upserts: dict[tuple[str, str], tuple[Any, ...]] = {}
                pending_msgs: dict[str, list[tuple[Any, ...]]] = defaultdict(list)

                def _stage_session_and_msgs(
                    *,
                    harness: str,
                    uid: str,
                    parent_uid: str | None,
                    subagent: bool,
                    title: str | None,
                    topic: str | None,
                    cwd: str | None,
                    models: list[str],
                    span_start: datetime | None,
                    span_end: datetime | None,
                    member_key: str,
                    member_path: str,
                    member_size: int,
                    line_count: int,
                    msg_items: list[tuple[str, int, str, str, datetime | None, dict[str, Any]]],
                ) -> None:
                    h = normalize_harness(harness) or str(harness)
                    u = str(uid)
                    hit = by_key.get((h, u)) or by_uid.get(u.lower())
                    if hit:
                        session_id, old_h, _, old_flags, old_data, old_meta, old_status, old_lo, old_hi, old_pid = hit
                        is_new = False
                    else:
                        session_id = str(ShardUUID.create(Shard.SESSIONS_SESSIONS))
                        old_h, old_flags, old_data, old_meta, old_status, old_lo, old_hi, old_pid = (
                            None, 0, {}, {}, None, None, None, None
                        )
                        is_new = True

                    obs = {
                        "source": "archive_backfill",
                        "source_id": member_key,
                        "address": member_key,
                        "harness": h,
                        "parent_uid": parent_uid,
                        "subagent": subagent or bool(parent_uid),
                        "cwd": cwd,
                        "title": title,
                        "topic": topic,
                        "models": models,
                        "began_at": _to_iso_utc(span_start),
                        "ended_at": _to_iso_utc(span_end),
                        "source_root": arc_label,
                        "source_roots": [arc_label],
                        "relation": "archive",
                        "stores": ["archive_backfill"],
                    }
                    reconstructed = reconstruct_session(
                        u,
                        {"kind": old_h, "data": old_data, "meta": old_meta, "span_start": old_lo, "span_end": old_hi}
                        if hit
                        else None,
                        [obs],
                    )
                    data_obj = dict(reconstructed["data"])
                    if "copy_status" not in data_obj:
                        data_obj["copy_status"] = "ready"
                    if "canonical_source" not in data_obj:
                        data_obj["canonical_source"] = member_key
                    if "state" not in data_obj:
                        data_obj["state"] = "completed"

                    merged_files = dict((old_meta or {}).get("files") or {})
                    new_file_entry = {
                        "source": "archive_backfill",
                        "source_root": arc_label,
                        "archive_uri": eff_uri,
                        "member_path": member_path,
                        "address": member_key,
                        "file_size": member_size,
                        "lines": line_count,
                        "began_at": _to_iso_utc(span_start),
                        "ended_at": _to_iso_utc(span_end),
                        "relation": "archive",
                        "read_at": now_iso,
                    }
                    prev_file_entry = merged_files.get(member_key) if isinstance(merged_files.get(member_key), dict) else None
                    merged_files[member_key], _ = merge_file_entry_preserving_read_at(prev_file_entry, new_file_entry)
                    meta_obj = dict(reconstructed["meta"])
                    if is_retired_session_title((old_meta or {}).get("display_name")) and not is_retired_session_title(meta_obj.get("display_name")):
                        meta_obj["display_name"] = old_meta["display_name"]
                    if is_retired_session_title((old_data or {}).get("title")) and not is_retired_session_title(data_obj.get("title")):
                        data_obj["title"] = old_data["title"]
                    meta_obj["files"] = merged_files
                    meta_obj["copies"] = len(merged_files)
                    meta_obj["managed_by"] = "dagster26"
                    meta_obj.pop("gone_at", None)

                    eff_parent_uid = reconstructed["parent_uid"]
                    parent_id = old_pid
                    if parent_id is None and eff_parent_uid:
                        p_hit = by_key.get((h, eff_parent_uid)) or by_uid.get(eff_parent_uid.lower())
                        if p_hit:
                            parent_id = p_hit[0]
                    eff_status = old_status if old_status in Status else str(Status.ACTIVE)
                    eff_status, eff_flags = enforce_retired_session_fields(
                        eff_status,
                        old_flags,
                        data_obj,
                        meta_obj,
                        extra_titles=(title, (old_meta or {}).get("display_name"), (old_data or {}).get("title")),
                        old_status=old_status,
                        old_flags=old_flags,
                    )
                    span_str = _to_span_str(reconstructed["span_start"], reconstructed["span_end"])
                    old_span_str = _to_span_str(old_lo, old_hi)
                    row_unchanged = bool(
                        not is_new
                        and h == old_h
                        and eff_status == old_status
                        and eff_flags == old_flags
                        and parent_id == old_pid
                        and span_str == old_span_str
                        and strip_nul(data_obj) == strip_nul(old_data or {})
                        and {k: v for k, v in strip_nul(meta_obj).items() if k != "reconstructed_at"}
                        == {k: v for k, v in strip_nul(old_meta or {}).items() if k != "reconstructed_at"}
                    )
                    if row_unchanged and (old_meta or {}).get("reconstructed_at") is not None:
                        meta_obj["reconstructed_at"] = (old_meta or {})["reconstructed_at"]
                    new_row = (
                        session_id,
                        h,
                        u,
                        eff_flags,
                        data_obj,
                        meta_obj,
                        eff_status,
                        reconstructed["span_start"],
                        reconstructed["span_end"],
                        parent_id,
                    )
                    by_key[(h, u)] = new_row
                    by_uid[u.lower()] = new_row
                    by_harness_ingested[h] += 1
                    if is_new:
                        summary["sessions_inserted"] += 1
                        touched_session_ids.add(session_id)
                    elif not row_unchanged:
                        summary["sessions_updated"] += 1
                        touched_session_ids.add(session_id)
                    if is_new or not row_unchanged:
                        session_upserts[(h, u)] = (
                            session_id,
                            "session",
                            h,
                            eff_status,
                            eff_flags,
                            parent_id,
                            span_str,
                            _json_dumps(data_obj),
                            _json_dumps(meta_obj),
                        )
                    for muid, line_no, mkind, mname, mts, mdata in msg_items:
                        touched_session_ids.add(session_id)
                        pending_msgs[session_id].append((
                            muid,
                            mkind,
                            line_no,
                            mname,
                            mts,
                            mdata,
                            member_key,
                        ))

                for m in chunk:
                    fp = staged.get(m.member_path)
                    if fp is None or not fp.is_file():
                        continue
                    member_key = f"{eff_uri}!{m.member_path}"
                    try:
                        if m.member_kind == "jsonl":
                            parsed = parse_session_file(
                                fp,
                                harness=m.harness_hint,
                                keep_messages=True,
                                strict=False,
                            )
                            if not parsed.harness or not parsed.uid:
                                continue
                            if since_dt is not None:
                                latest = parsed.span_end or parsed.span_start
                                if latest is not None and latest.astimezone(UTC) < since_dt:
                                    summary["members_skipped_cutoff"] += 1
                                    continue
                            m_items = [
                                (
                                    str((msg.meta or {}).get("uid") or uuid5(NAMESPACE, f"{parsed.harness}/{parsed.uid}/{idx}")),
                                    int((msg.meta or {}).get("line") or idx),
                                    str(msg.type or "message"),
                                    _no_nul(msg.name or str(msg.type or "message")) or "message",
                                    msg.ts,
                                    msg.data if isinstance(msg.data, dict) else {},
                                )
                                for idx, msg in enumerate(parsed.messages, 1)
                            ]
                            _stage_session_and_msgs(
                                harness=parsed.harness,
                                uid=parsed.uid,
                                parent_uid=parsed.parent_uid,
                                subagent=parsed.subagent,
                                title=parsed.title,
                                topic=parsed.topic,
                                cwd=parsed.cwd,
                                models=list(parsed.models),
                                span_start=parsed.span_start,
                                span_end=parsed.span_end,
                                member_key=member_key,
                                member_path=m.member_path,
                                member_size=m.size,
                                line_count=parsed.line_count,
                                msg_items=m_items,
                            )
                        elif m.member_kind == "export_json":
                            exp_sessions = list(ExportHandler.sessions(fp))
                            if not exp_sessions:
                                continue
                            raw_type = exp_sessions[0].type
                            harness = "claude_ai" if raw_type == "claude" else (normalize_harness(raw_type) or str(raw_type))
                            raw_convs = json.loads(fp.read_text(encoding="utf-8", errors="replace"), strict=False)
                            conv_by_uid: dict[str, dict[str, Any]] = {}
                            for conv in raw_convs if isinstance(raw_convs, list) else ():
                                if not isinstance(conv, dict):
                                    continue
                                for k in ExportHandler.IDS[raw_type]:
                                    v = conv.get(k)
                                    if isinstance(v, str) and v.strip():
                                        conv_by_uid[v.strip().lower()] = conv
                                        break
                            for sess in exp_sessions:
                                uid, _, _, _ = normalize_session_uid(sess.uid)
                                if not uid:
                                    continue
                                if since_dt is not None:
                                    latest = (sess.span.end or sess.span.start) if sess.span else None
                                    if latest is None or latest.astimezone(UTC) < since_dt:
                                        continue
                                raw_conv = conv_by_uid.get(uid.lower())
                                m_items = []
                                if raw_conv is not None:
                                    for idx, (role, content, ts_raw) in enumerate(ExportHandler._messages_of(raw_type, raw_conv), 1):
                                        role_s = str(role or "unknown").strip().lower()
                                        mkind = "user" if role_s in ("human", "user") else ("assistant" if role_s in ("assistant", "model") else role_s)
                                        if isinstance(content, list):
                                            text_s = "\n".join(str(x.get("text", "") if isinstance(x, dict) else x) for x in content if x)
                                        else:
                                            text_s = str(content or "")
                                        m_items.append((
                                            str(uuid5(NAMESPACE, f"{harness}/{uid}/{idx}")),
                                            idx,
                                            mkind,
                                            _no_nul(first_line(text_s) or mkind) or mkind,
                                            valid_session_time(ts_raw),
                                            {"role": role_s, "content": text_s},
                                        ))
                                _stage_session_and_msgs(
                                    harness=harness,
                                    uid=uid,
                                    parent_uid=None,
                                    subagent=False,
                                    title=_no_nul(sess.data.get("title") or sess.name),
                                    topic=_no_nul(sess.data.get("topic") or sess.data.get("title") or sess.name),
                                    cwd=None,
                                    models=sorted(str(x) for x in (sess.data.get("models") or ()) if x),
                                    span_start=sess.span.start if sess.span else None,
                                    span_end=sess.span.end if sess.span else None,
                                    member_key=member_key,
                                    member_path=m.member_path,
                                    member_size=m.size,
                                    line_count=len(m_items),
                                    msg_items=m_items,
                                )
                        elif m.member_kind == "hermes_json":
                            parsed_h = parse_hermes_session_json(fp)
                            if not parsed_h:
                                continue
                            if since_dt is not None:
                                latest = parsed_h["span_end"] or parsed_h["span_start"]
                                if latest is not None and latest.astimezone(UTC) < since_dt:
                                    summary["members_skipped_cutoff"] += 1
                                    continue
                            m_items = [
                                (
                                    msg["uid"],
                                    msg["line_no"],
                                    msg["kind"],
                                    msg["name"] or msg["kind"],
                                    msg["ts"],
                                    msg["data"],
                                )
                                for msg in parsed_h["messages"]
                            ]
                            _stage_session_and_msgs(
                                harness="hermes",
                                uid=parsed_h["uid"],
                                parent_uid=None,
                                subagent=False,
                                title=parsed_h["title"],
                                topic=parsed_h["topic"],
                                cwd=parsed_h["cwd"],
                                models=parsed_h["models"],
                                span_start=parsed_h["span_start"],
                                span_end=parsed_h["span_end"],
                                member_key=member_key,
                                member_path=m.member_path,
                                member_size=m.size,
                                line_count=len(m_items),
                                msg_items=m_items,
                            )
                    except Exception as exc:
                        if len(summary["errors"]) < 25:
                            summary["errors"].append(f"{m.member_path}: {exc}")

                with pg.cursor() as cur:
                    if session_upserts:
                        execute_values(
                            cur,
                            f"""
                            INSERT INTO sessions.sessions (
                                id, type, kind, status, flags, parent_id, span, data, meta, updated
                            )
                            VALUES %s
                            ON CONFLICT (id) DO UPDATE SET
                                kind = EXCLUDED.kind,
                                status = {CONFLICT_STATUS_SQL},
                                flags = {CONFLICT_FLAGS_SQL},
                                parent_id = coalesce(EXCLUDED.parent_id, sessions.sessions.parent_id),
                                span = CASE
                                    WHEN sessions.sessions.span IS NULL THEN EXCLUDED.span
                                    WHEN EXCLUDED.span IS NULL THEN sessions.sessions.span
                                    ELSE tstzrange(
                                        least(lower(sessions.sessions.span), lower(EXCLUDED.span)),
                                        greatest(upper(sessions.sessions.span), upper(EXCLUDED.span)),
                                        '[]'
                                    )
                                END,
                                data = (EXCLUDED.data || {CONFLICT_DATA_ARCHIVE_SUFFIX_SQL}),
                                meta = {CONFLICT_META_SQL},
                                updated = now()
                            WHERE (sessions.sessions.flags & {int(READ_ONLY)}) = 0
                              AND (
                                  sessions.sessions.kind,
                                  sessions.sessions.status,
                                  sessions.sessions.flags,
                                  sessions.sessions.parent_id,
                                  sessions.sessions.span,
                                  sessions.sessions.data,
                                  sessions.sessions.meta
                              ) IS DISTINCT FROM (
                                  EXCLUDED.kind,
                                  {CONFLICT_STATUS_SQL},
                                  {CONFLICT_FLAGS_SQL},
                                  coalesce(EXCLUDED.parent_id, sessions.sessions.parent_id),
                                  CASE
                                      WHEN sessions.sessions.span IS NULL THEN EXCLUDED.span
                                      WHEN EXCLUDED.span IS NULL THEN sessions.sessions.span
                                      ELSE tstzrange(
                                          least(lower(sessions.sessions.span), lower(EXCLUDED.span)),
                                          greatest(upper(sessions.sessions.span), upper(EXCLUDED.span)),
                                          '[]'
                                      )
                                  END,
                                  (EXCLUDED.data || {CONFLICT_DATA_ARCHIVE_SUFFIX_SQL}),
                                  {CONFLICT_META_SQL}
                              )
                            """,
                            list(session_upserts.values()),
                            template="(%s::uuid, %s, %s, %s, %s, %s::uuid, %s::tstzrange, %s::jsonb, %s::jsonb, now())",
                            page_size=500,
                        )

                    if pending_msgs:
                        sids_chunk = sorted(pending_msgs.keys())
                        cur.execute(
                            """
                            SELECT parent_id::text, meta->>'uid'
                            FROM ONLY sessions.messages
                            WHERE parent_id = ANY(%s::uuid[]) AND meta->>'uid' IS NOT NULL
                            """,
                            (sids_chunk,),
                        )
                        existing_muids = {(str(r[0]), str(r[1])) for r in cur.fetchall()}
                        msg_insert_rows: list[tuple[Any, ...]] = []
                        for sid, mlist in pending_msgs.items():
                            for muid, mkind, line_no, mname, mts, mdata, member_key in mlist:
                                if (sid, muid) in existing_muids:
                                    continue
                                existing_muids.add((sid, muid))
                                mts_valid = valid_session_time(mts)
                                mspan = Span(ts=mts_valid).to_tstzrange() if mts_valid else None
                                msg_meta = {
                                    "uid": muid,
                                    "display_name": mname,
                                    "line": line_no,
                                    "source": "archive_backfill",
                                    "source_rel_path": member_key,
                                    "managed_by": "dagster26",
                                }
                                msg_insert_rows.append((
                                    str(ShardUUID.create(Shard.SESSIONS_MESSAGES)),
                                    "message",
                                    mkind,
                                    str(Status.ACTIVE),
                                    int(Flags.NONE),
                                    sid,
                                    mspan,
                                    _json_dumps(mdata),
                                    _json_dumps(msg_meta),
                                ))
                        if msg_insert_rows:
                            execute_values(
                                cur,
                                """
                                INSERT INTO sessions.messages (
                                    id, type, kind, status, flags, parent_id, span, data, meta, updated
                                )
                                VALUES %s
                                ON CONFLICT DO NOTHING
                                """,
                                msg_insert_rows,
                                template="(%s::uuid, %s, %s, %s, %s, %s::uuid, %s::tstzrange, %s::jsonb, %s::jsonb, now())",
                                page_size=500,
                            )
                            summary["messages_inserted"] += len(msg_insert_rows)
                if owns_conn:
                    pg.commit()

        if touched_session_ids:
            with pg.cursor() as cur:
                # Adopt waiting subagents & refresh stored_messages count on touched sessions.
                cur.execute(
                    """
                    UPDATE sessions.sessions child
                    SET parent_id = parent.id, updated = now()
                    FROM ONLY sessions.sessions parent
                    WHERE child.id = ANY(%s::uuid[])
                      AND child.parent_id IS NULL
                      AND child.meta->>'parent_uid' IS NOT NULL
                      AND parent.meta->>'uid' = child.meta->>'parent_uid'
                      AND parent.id <> child.id
                    """,
                    (sorted(touched_session_ids),),
                )
                cur.execute(
                    """
                    WITH mc AS (
                        SELECT
                            parent_id,
                            count(*)::int AS cnt,
                            count(*) FILTER (WHERE kind IN ('user', 'assistant'))::int AS turns_m,
                            count(*) FILTER (WHERE kind = 'user')::int AS human_m
                        FROM ONLY sessions.messages
                        WHERE parent_id = ANY(%s::uuid[])
                        GROUP BY parent_id
                    )
                    UPDATE sessions.sessions s
                    SET data = s.data || jsonb_build_object(
                            'stored_messages', coalesce(mc.cnt, 0),
                            'messages', greatest(coalesce((s.data->>'messages')::int, 0), mc.cnt),
                            'turns', greatest(coalesce((s.data->>'turns')::int, 0), mc.turns_m),
                            'human', greatest(coalesce((s.data->>'human')::int, 0), mc.human_m)
                        ),
                        updated = now()
                    FROM mc
                    WHERE s.id = mc.parent_id
                      AND (s.flags & %s) = 0
                      AND s.data IS DISTINCT FROM (
                          s.data || jsonb_build_object(
                              'stored_messages', coalesce(mc.cnt, 0),
                              'messages', greatest(coalesce((s.data->>'messages')::int, 0), mc.cnt),
                              'turns', greatest(coalesce((s.data->>'turns')::int, 0), mc.turns_m),
                              'human', greatest(coalesce((s.data->>'human')::int, 0), mc.human_m)
                          )
                      )
                    """,
                    (sorted(touched_session_ids), int(READ_ONLY)),
                )
            if owns_conn:
                pg.commit()
    except Exception:
        if owns_conn:
            pg.rollback()
        raise
    finally:
        if owns_conn:
            pg.close()

    summary["by_harness"] = dict(sorted(by_harness_ingested.items()))
    log(
        f"archive backfill complete ({local_path.name}): extracted={summary['members_extracted']}, "
        f"sessions_inserted={summary['sessions_inserted']}, sessions_updated={summary['sessions_updated']}, "
        f"messages_inserted={summary['messages_inserted']}, errors={len(summary['errors'])}"
    )
    return summary
