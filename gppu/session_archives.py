"""Shared LLM log archive candidate classifier, zero-extraction inspector, and selective extractor.

Reuses `gppu.fs.archives` (`list_archive`, `detect_archive_format`) and `gppu.session_registry`
so Dagster26 (`sessions`) and local CLI/TUI tools (`RAN/Hosts/tui/sessions-clean.py`) share the
exact same archive candidate rules, zero-extraction inspection, and selective extraction logic.
"""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .fs.archives import (
    DEFAULT_MAX_MEMBERS,
    DEFAULT_MAX_NESTED_DEPTH,
    DEFAULT_MAX_STREAM_BYTES,
    ArchiveListing,
    detect_archive_format,
    list_archive,
)
from .session_registry import normalize_harness, normalize_session_uid

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
AGENT_STEM_RE = re.compile(r"^agent-([0-9a-z_-]+)$", re.I)
HERMES_SESSION_RE = re.compile(r"^(session_[0-9a-z_-]+)\.json$", re.I)
EXPORT_JSON_RE = re.compile(r"^conversations(?:-\d+)?\.json$", re.I)
CHATGPT_EXPORT_ZIP_RE = re.compile(r"[0-9a-f]{32,64}-\d{4}-\d{2}-\d{2}-.*\.zip$", re.I)
CLAUDE_EXPORT_ZIP_RE = re.compile(r"data-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}.*\.zip$", re.I)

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
    stem = base[:-6] if base.lower().endswith(".jsonl") else (base[:-5] if base.lower().endswith(".json") else base)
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

    if base_low.endswith(".jsonl"):
        if base_low.startswith(("mcp_", "stats", "telemetry", "metrics", "audit", "debug")):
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
    if "export_json" in kinds and len(members) <= 20:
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
        list_file.write_text("\n".join(wanted) + "\n", encoding="utf-8")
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
