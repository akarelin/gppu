"""Source-agnostic folder identification for Linked Data 0.4.1 `fs` (`0x10`).

Identifies Git repositories (`repo`), project folders (`project_folder`), partitioned roots
(`projects`, `work`), session folders (`sessionfolder`), and plain folders (`folder`) from path
segments and direct child names alone — working identically over local filesystems, SMB shares,
and Microsoft 365 (OneDrive / SharePoint) Graph drive item trees.

Conventions followed:
- `_Standards/Linked Data/Linked Data.md` v0.4.1 (# fs: `0x1000..0x1010`, archive -> `RO`, ignored -> `HIDDEN`)
- `_Standards/Conventions/Repositories.md` (top-level `Projects`, `Processes`, `Systems`, `Services`, `Scripts`, `archive`, `docs`, `shared`, `_config`)
- `_Projects/FileIndexer/Locations to index.md` (`m365://<tenant>/sharepoint[/<site>]/files/<drive>[/<rel>]`)
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ..core import Flags, Span

REPO_SPECIAL_FOLDERS: tuple[str, ...] = (
    "Projects",
    "Processes",
    "Systems",
    "Services",
    "Scripts",
    "archive",
    "docs",
    "shared",
    "_config",
)
REPO_PROJECT_CONTAINERS: dict[str, str] = {
    "projects": "repo_project",
    "systems": "repo_system",
    "processes": "repo_process",
    "services": "repo_service",
}
ARCHIVE_DIR_NAMES: frozenset[str] = frozenset(
    {
        "archive",
        "archive_us",
        "archive.llm",
        "archives",
        ".slop",
    }
)
IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".svn",
        ".hg",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        "site-packages",
        ".bun",
        ".npm",
        ".pnpm-store",
        ".yarn",
        ".idea",
        ".vscode",
        ".vscode-server",
        ".vscode-insiders",
        ".antigravity-server",
        ".ruff_cache",
        ".pytest_cache",
        ".mypy_cache",
        ".tox",
        ".eggs",
        ".ritemark",
        ".SynologyWorking Directory",
        ".SynologyWorkingDirectory",
        ".dropbox.cache",
        "#recycle",
        "#snapshot",
        "@eaDir",
        "@tmp",
        "$RECYCLE.BIN",
        "RECYCLE.BIN",
        "System Volume Information",
        "OneDriveTemp",
        "Cache",
        ".cache",
        "__MACOSX",
        "_tcl_data",
        "_tk_data",
    }
)
IGNORED_DIR_NAMES_FOLD: frozenset[str] = frozenset(name.casefold() for name in IGNORED_DIR_NAMES)
NON_PROJECT_ANCESTORS_FOLD: frozenset[str] = frozenset(
    {
        "extensions",
        "plugins",
        "vendor",
        "third_party",
        "third-party",
        "libs",
        "lib",
        "packages",
        "dist",
        "build",
        "_internal",
        "portableapps",
        "tools",
        "graphs",
        "assets",
        "static",
    }
)
NON_PARTITION_ANCESTORS_FOLD: frozenset[str] = frozenset(
    {
        *ARCHIVE_DIR_NAMES,
        "tools",
        "portableapps",
        "_internal",
        "notebooks",
        "archived notes",
        "sd",
    }
)
_YEAR_DIR_RE = re.compile(r"^20\d{2}$")

STRONG_PROJECT_MARKER_FILES: frozenset[str] = frozenset(
    {
        "spec.md",
        "project.godot",
        "dbt_project.yml",
    }
)
PROJECT_MARKER_FILES: frozenset[str] = frozenset(
    {
        *STRONG_PROJECT_MARKER_FILES,
        "pyproject.toml",
        "package.json",
        "cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "cmakelists.txt",
        "dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
    }
)
PROJECT_MARKER_PREFIXES: tuple[str, ...] = ("plan_", "spec_")
ONEDRIVE_PROJECTS_ROOTS: frozenset[str] = frozenset({"projects", "projects everlasting"})

_MONTH_RE = re.compile(r"^(?:0[1-9]|1[0-2])$")
_DAY_RE = re.compile(r"^(?:0[1-9]|[12]\d|3[01])$")
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.I,
)
_LEADING_DATE_RE = re.compile(
    r"^(?P<date>(?:20\d{2}-\d{2}-\d{2}|20\d{2}-\d{2}|20\d{2}|\d{6}))(?=$|[\s_.-])"
)
_TAG_RE = re.compile(r"(?:^|\s)#([A-Za-z0-9][A-Za-z0-9_-]*)")
_GIT_SECTION_RE = re.compile(r'^\s*\[\s*remote\s+"([^"]+)"\s*\]\s*$')
_GIT_BRANCH_SECTION_RE = re.compile(r'^\s*\[\s*branch\s+"([^"]+)"\s*\]\s*$')
_GIT_ANY_SECTION_RE = re.compile(r"^\s*\[.+\]\s*$")
_GIT_URL_RE = re.compile(r"^\s*url\s*=\s*(.+?)\s*$")
_GIT_REMOTE_RE = re.compile(r"^\s*remote\s*=\s*(.+?)\s*$")
_GIT_MERGE_RE = re.compile(r"^\s*merge\s*=\s*(.+?)\s*$")
_GIT_SCP_RE = re.compile(r"^(?:[^@/\s]+@)?(?P<host>[^:/\s]+):(?P<path>.+)$")
_COMPOSE_SUFFIXES: tuple[str, ...] = ("-compose.yml", "-compose.yaml", "-compose-five.yml")
WINDOWS_OFFLINE_ATTRS: int = 0x445000  # OFFLINE | RECALL_ON_OPEN | RECALL_ON_DATA_ACCESS
SESSION_IGNORED_FILENAMES: frozenset[str] = frozenset({"journal.jsonl", "history.jsonl"})
SESSION_SKIP_DIRS: frozenset[str] = frozenset(
    {
        *(IGNORED_DIR_NAMES_FOLD - {"cache", ".cache"}),
        "claude.not",
        "chunks",
        "backups",
        "sessions-samples",
    }
)
SESSION_CONTAINER_HINTS: dict[str, str | None] = {
    ".claude": "cc",
    "dotclaude": "cc",
    ".codex": "cx",
    "dotcodex": "cx",
    ".hermes": "hermes",
    "hermes": "hermes",
    ".openclaw": "openclaw",
    "openclaw": "openclaw",
    "sessions": None,
    "_session": None,
    "native-transcripts": None,
    "damaged-mirrors": None,
    "subagents": "cc",
}
_ROLLOUT_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(?P<uid>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
    re.I,
)
_PREFIXED_SESSION_FILE_RE = re.compile(
    r"^(?P<harness>cc|cx)-(?P<uid>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
    re.I,
)
_AGENT_FILE_RE = re.compile(r"^agent-(?P<uid>[A-Za-z0-9_-]+)\.jsonl$", re.I)
_GEMINI_CHAT_FILE_RE = re.compile(r"^session-\d{4}-\d{2}-\d{2}T.+\.jsonl$", re.I)
_EXPORT_FILE_RE = re.compile(r"^conversations(?:-[A-Za-z0-9_-]+)?\.json$", re.I)
_AGY_TRANSCRIPT_FILES: frozenset[str] = frozenset({"transcript.jsonl", "transcript_full.jsonl"})

_PLACEHOLDER_DATES: frozenset[tuple[int, int, int]] = frozenset(
    {
        (1601, 1, 1),
        (1970, 1, 1),
        (1980, 1, 1),
    }
)


@dataclass(frozen=True)
class FolderIdentity:
    """Deterministic classification result for a single folder across any storage backend."""

    type: str
    kind: str | None = None
    name: str = ""
    project_name: str | None = None
    date_prefix: str | None = None
    tags: tuple[str, ...] = ()
    signals: tuple[str, ...] = ()
    is_repo: bool = False
    is_project_folder: bool = False
    in_archive: bool = False
    flags: Flags = Flags.NONE
    repo: dict[str, Any] | None = None
    project_markers: tuple[str, ...] = ()

    def to_data(self) -> dict[str, Any]:
        """Serialize operational folder classification fields for LD 0.4.1 `fs.files.data`."""
        payload: dict[str, Any] = {
            "is_folder": True,
            "is_repo": self.is_repo,
            "is_project_folder": self.is_project_folder,
            "in_archive": self.in_archive,
            "signals": list(self.signals),
        }
        if self.project_name is not None:
            payload["project_name"] = self.project_name
        if self.date_prefix is not None:
            payload["date_prefix"] = self.date_prefix
        if self.tags:
            payload["tags"] = list(self.tags)
        if self.project_markers:
            payload["project_markers"] = list(self.project_markers)
        if self.repo is not None:
            payload["repo"] = dict(self.repo)
        return payload


@dataclass(frozen=True)
class ScannedFolder:
    """One local folder scanned with direct statistics and `FolderIdentity`."""

    path: Path
    rel_path: str
    parent_rel_path: str | None
    identity: FolderIdentity
    files: int = 0
    folders: int = 0
    bytes: int = 0
    created_at: datetime | None = None
    modified_at: datetime | None = None
    span: Span | None = None
    child_names: tuple[str, ...] = field(default_factory=tuple)


def normalize_remote_slug(url: str | None) -> str | None:
    """Normalize a Git remote URL into a canonical `host/owner/repo` slug for mirror deduplication."""
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw:
        return None
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").casefold()
        path = parsed.path.strip("/")
    elif match := _GIT_SCP_RE.match(raw):
        host = match.group("host").casefold()
        path = match.group("path").strip("/")
    else:
        return raw.rstrip("/").removesuffix(".git")
    if path.casefold().endswith(".git"):
        path = path[:-4]
    path = path.strip("/")
    if not host or not path:
        return None
    return f"{host}/{path}"


def short_remote_slug(slug_or_url: str | None) -> str | None:
    """Short human display slug for a Git remote (`github.com/akarelin/CRAP` -> `akarelin/CRAP`)."""
    if not slug_or_url:
        return None
    slug = normalize_remote_slug(slug_or_url) if ("://" in slug_or_url or "@" in slug_or_url) else slug_or_url.strip().rstrip("/")
    if not slug:
        return None
    low = slug.casefold()
    if low.startswith("github.com/"):
        return slug[len("github.com/"):]
    return slug


def read_git_metadata(path: str | Path) -> dict[str, Any] | None:
    """Read Git repository metadata directly from `.git` without invoking subprocesses.

    Supports normal repositories (`.git/` directory), worktrees (`.git` file + `commondir`),
    and submodules (`.git` file pointing into `.git/modules/...`).
    """
    folder = Path(path)
    dot_git = folder / ".git"
    if not os.path.lexists(dot_git):
        return None

    is_worktree = False
    is_submodule = False
    git_dir: Path | None = None
    common_dir: Path | None = None

    if dot_git.is_dir():
        git_dir = dot_git
        common_dir = dot_git
    elif dot_git.is_file():
        try:
            first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        except (OSError, IndexError):
            first_line = ""
        if first_line.lower().startswith("gitdir:"):
            target = first_line.split(":", 1)[1].strip()
            resolved = Path(target)
            if not resolved.is_absolute():
                resolved = (folder / resolved).resolve()
            git_dir = resolved
            parts_lower = [p.casefold() for p in git_dir.parts]
            if "modules" in parts_lower:
                is_submodule = True
            elif "worktrees" in parts_lower:
                is_worktree = True
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                is_worktree = not is_submodule
                try:
                    common_rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    common_dir = (git_dir / common_rel).resolve() if common_rel else git_dir
                except OSError:
                    common_dir = git_dir
            else:
                common_dir = git_dir

    branch: str | None = None
    head: str | None = None
    if git_dir is not None and (git_dir / "HEAD").is_file():
        try:
            head_raw = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
            if head_raw.startswith("ref:"):
                ref = head_raw.split(":", 1)[1].strip()
                head = ref
                branch = ref.removeprefix("refs/heads/")
            elif head_raw:
                head = head_raw
        except OSError:
            pass

    remotes: dict[str, str] = {}
    branches_cfg: dict[str, dict[str, str]] = {}
    config_file = (common_dir or git_dir) / "config" if (common_dir or git_dir) is not None else None
    if config_file is not None and config_file.is_file():
        try:
            current_remote: str | None = None
            current_branch_cfg: str | None = None
            for line in config_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if sec := _GIT_SECTION_RE.match(line):
                    current_remote = sec.group(1)
                    current_branch_cfg = None
                elif bsec := _GIT_BRANCH_SECTION_RE.match(line):
                    current_remote = None
                    current_branch_cfg = bsec.group(1)
                    branches_cfg.setdefault(current_branch_cfg, {})
                elif _GIT_ANY_SECTION_RE.match(line):
                    current_remote = None
                    current_branch_cfg = None
                elif current_remote and (url_match := _GIT_URL_RE.match(line)):
                    remotes.setdefault(current_remote, url_match.group(1).strip())
                elif current_branch_cfg:
                    if rem_match := _GIT_REMOTE_RE.match(line):
                        branches_cfg[current_branch_cfg]["remote"] = rem_match.group(1).strip()
                    elif merge_match := _GIT_MERGE_RE.match(line):
                        branches_cfg[current_branch_cfg]["merge"] = merge_match.group(1).strip()
        except OSError:
            pass

    upstream_remote: str | None = None
    upstream_branch: str | None = None
    upstream: str | None = None
    if branch and branch in branches_cfg:
        binfo = branches_cfg[branch]
        if binfo.get("remote") and binfo.get("merge"):
            upstream_remote = binfo["remote"]
            upstream_branch = binfo["merge"].removeprefix("refs/heads/")
            upstream = f"{upstream_remote}/{upstream_branch}"

    remote_url = (
        (remotes.get(upstream_remote) if upstream_remote else None)
        or remotes.get("origin")
        or (next(iter(remotes.values())) if remotes else None)
    )
    remote_slug = normalize_remote_slug(remote_url)
    upstream_url = remotes.get(upstream_remote) if upstream_remote else remote_url
    upstream_slug = normalize_remote_slug(upstream_url)

    present_dirs: set[str] = set()
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if entry.is_dir(follow_symlinks=False):
                    present_dirs.add(entry.name)
    except OSError:
        pass
    special_folders = [name for name in REPO_SPECIAL_FOLDERS if name in present_dirs]

    kind = "git_submodule" if is_submodule else "git_worktree" if is_worktree else "git"
    return {
        "kind": kind,
        "remote_url": remote_url,
        "remote_slug": remote_slug,
        "short_remote": short_remote_slug(remote_slug),
        "remotes": remotes,
        "branch": branch,
        "head": head,
        "upstream": upstream,
        "upstream_remote": upstream_remote,
        "upstream_branch": upstream_branch,
        "upstream_url": upstream_url,
        "upstream_slug": upstream_slug,
        "short_upstream": short_remote_slug(upstream_slug),
        "is_worktree": is_worktree,
        "is_submodule": is_submodule,
        "special_folders": special_folders,
    }


def read_git_status(path: str | Path, *, timeout: float = 2.0) -> dict[str, Any] | None:
    """Read live Git upstream, ahead/behind commit counts, and uncommitted working-tree changes.

    Runs `git --no-optional-locks status --porcelain=v2 --branch` strictly read-only on a local
    repository folder and combines the result with :func:`read_git_metadata`.
    """
    meta = read_git_metadata(path)
    if meta is None:
        return None
    folder = Path(path)
    result = dict(meta)
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(folder), "status", "--porcelain=v2", "--branch"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result["status_live"] = False
        result["status_error"] = f"{type(exc).__name__}: {exc}"
        return result

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()[0]
        result["status_live"] = False
        result["status_error"] = err
        return result

    branch = result.get("branch")
    upstream = result.get("upstream")
    ahead: int | None = None
    behind: int | None = None
    has_initial_only = False
    staged = 0
    modified = 0
    untracked = 0
    unmerged = 0
    dirty_files = 0

    for line in proc.stdout.splitlines():
        if line.startswith("# branch.oid "):
            if line.split(" ", 2)[2].strip() == "(initial)":
                has_initial_only = True
        elif line.startswith("# branch.head "):
            head_name = line.split(" ", 2)[2].strip()
            branch = None if head_name == "(detached)" else head_name
        elif line.startswith("# branch.upstream "):
            upstream = line.split(" ", 2)[2].strip() or None
        elif line.startswith("# branch.ab "):
            parts = line.split()
            if len(parts) >= 4:
                try:
                    ahead = int(parts[2].lstrip("+"))
                    behind = abs(int(parts[3]))
                except ValueError:
                    pass
        elif line.startswith(("1 ", "2 ")):
            dirty_files += 1
            xy = line[2:4]
            if len(xy) == 2:
                if xy[0] != ".":
                    staged += 1
                if xy[1] != ".":
                    modified += 1
        elif line.startswith("u "):
            dirty_files += 1
            unmerged += 1
        elif line.startswith("? "):
            dirty_files += 1
            untracked += 1

    remotes = result.get("remotes") or {}
    upstream_remote = upstream.split("/", 1)[0] if upstream and "/" in upstream else result.get("upstream_remote")
    upstream_url = remotes.get(upstream_remote) if upstream_remote else result.get("remote_url")
    upstream_slug = normalize_remote_slug(upstream_url)

    result.update(
        {
            "branch": branch,
            "upstream": upstream,
            "upstream_remote": upstream_remote,
            "upstream_url": upstream_url,
            "upstream_slug": upstream_slug,
            "short_upstream": short_remote_slug(upstream_slug),
            "ahead": ahead,
            "behind": behind,
            "staged": staged,
            "modified": modified,
            "untracked": untracked,
            "unmerged": unmerged,
            "dirty_files": dirty_files,
            "is_dirty": dirty_files > 0,
            "has_unpushed": bool((ahead or 0) > 0 or (upstream is None and branch is not None and not has_initial_only)),
            "status_live": True,
        }
    )
    return result


def extract_project_meta(name: str) -> tuple[str, str | None, tuple[str, ...]]:
    """Extract canonical `(project_name, date_prefix, tags)` from a folder name.

    Examples:
        `260906 #Creative Tiger Walkby` -> `('Tiger Walkby', '260906', ('creative',))`
        `2026-10 #creative Neuralese, please!` -> `('Neuralese, please!', '2026-10', ('creative',))`
        `261013-suntrust-docs4` -> `('suntrust-docs4', '261013', ())`
        `Dagster26` -> `('Dagster26', None, ())`
    """
    raw = name.strip()
    date_prefix: str | None = None
    rest = raw
    if match := _LEADING_DATE_RE.match(raw):
        date_prefix = match.group("date")
        rest = raw[match.end():].lstrip(" -_.")

    tags_list: list[str] = []
    seen_tags: set[str] = set()
    for tag_match in _TAG_RE.finditer(rest):
        slug = tag_match.group(1).casefold()
        if slug not in seen_tags:
            seen_tags.add(slug)
            tags_list.append(slug)
    cleaned = _TAG_RE.sub(" ", rest)
    cleaned = " ".join(cleaned.split()).strip(" -_")
    project_name = cleaned or raw
    return project_name, date_prefix, tuple(tags_list)


def _match_project_markers(child_names: Collection[str]) -> tuple[str, ...]:
    markers: list[str] = []
    for child in sorted(child_names, key=str.casefold):
        lower = child.casefold()
        if (
            lower in PROJECT_MARKER_FILES
            or (lower.endswith(".md") and lower.startswith(PROJECT_MARKER_PREFIXES))
            or lower.endswith(_COMPOSE_SUFFIXES)
        ):
            markers.append(child)
    return tuple(markers)


def _has_strong_project_marker(markers: Sequence[str]) -> bool:
    for marker in markers:
        lower = marker.casefold()
        if (
            lower in STRONG_PROJECT_MARKER_FILES
            or (lower.endswith(".md") and lower.startswith(PROJECT_MARKER_PREFIXES))
        ):
            return True
    return False


def _is_session_folder_parts(parts: Sequence[str]) -> bool:
    lowered = [p.casefold() for p in parts if p]
    if not lowered:
        return False
    if lowered[-1] == ".hermes":
        return True
    if len(lowered) >= 2 and lowered[-2] == ".gemini" and lowered[-1] in ("antigravity", "antigravity-cli"):
        return True
    if (
        len(lowered) >= 4
        and lowered[-4] == ".gemini"
        and lowered[-3] in ("antigravity", "antigravity-cli")
        and lowered[-2] == "brain"
        and _UUID_RE.fullmatch(parts[-1])
    ):
        return True
    return False


def _normalize_parts(parts: Sequence[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for part in parts:
        p = str(part).strip("/\\")
        if p and p != ".":
            cleaned.append(p)
    return tuple(cleaned)


def identify_folder(
    parts: Sequence[str],
    child_names: Collection[str] = (),
    *,
    location_kind: str | None = None,
    repo_root_parts: Sequence[str] | None = None,
    git_info: Mapping[str, Any] | None = None,
) -> FolderIdentity:
    """Classify a folder from its path segments and direct child names alone.

    Works identically for local paths (`Path.parts`), SMB paths, and M365 Graph drive paths.
    """
    norm_parts = _normalize_parts(parts)
    name = norm_parts[-1] if norm_parts else ""
    name_fold = name.casefold()
    child_set = {str(c) for c in child_names}
    child_fold = {c.casefold() for c in child_set}

    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in norm_parts)
    base_flags = Flags.RO if in_archive else Flags.NONE

    if _is_session_folder_parts(norm_parts):
        return FolderIdentity(
            type="sessionfolder",
            kind="session_folder",
            name=name,
            signals=("session_folder_path",),
            in_archive=in_archive,
            flags=base_flags,
        )

    if name_fold in IGNORED_DIR_NAMES_FOLD or (name.startswith(".") and name not in (".", "..")):
        return FolderIdentity(
            type="ignored",
            kind="ignored",
            name=name,
            signals=(f"ignored_dir:{name}",),
            in_archive=in_archive,
            flags=base_flags | Flags.HIDDEN,
        )

    signals: list[str] = []
    markers = _match_project_markers(child_set)

    # 1. Detect Git repository (by `.git` child entry or pre-read `git_info`)
    is_repo = ".git" in child_fold or git_info is not None
    repo_payload: dict[str, Any] | None = None
    repo_kind: str | None = None
    if is_repo:
        if git_info is not None:
            repo_payload = dict(git_info)
            repo_kind = str(repo_payload.get("kind") or "git")
        else:
            special = [s for s in REPO_SPECIAL_FOLDERS if s in child_set]
            repo_kind = "git"
            repo_payload = {
                "kind": repo_kind,
                "remote_url": None,
                "remote_slug": None,
                "remotes": {},
                "branch": None,
                "head": None,
                "is_worktree": False,
                "is_submodule": False,
                "special_folders": special,
            }
        signals.append("marker:.git")
        if repo_payload.get("remote_slug"):
            signals.append(f"git_remote:{repo_payload['remote_slug']}")
        if repo_payload.get("special_folders"):
            signals.append("repo_special_folders:" + ",".join(repo_payload["special_folders"]))

    # 2. Detect partitioned roots and project folder contexts
    is_project_folder = False
    project_kind: str | None = None
    root_type: str | None = None
    root_kind: str | None = None

    repo_prefix = _normalize_parts(repo_root_parts) if repo_root_parts is not None else None
    inside_repo_rel: tuple[str, ...] | None = None
    if repo_prefix and len(norm_parts) > len(repo_prefix) and tuple(p.casefold() for p in norm_parts[: len(repo_prefix)]) == tuple(p.casefold() for p in repo_prefix):
        inside_repo_rel = norm_parts[len(repo_prefix) :]

    # 2a. Inside a Git repository (`Repositories.md` layout)
    if inside_repo_rel:
        top_section = inside_repo_rel[0].casefold()
        if len(inside_repo_rel) == 1 and top_section in REPO_PROJECT_CONTAINERS:
            root_type = "projects" if top_section == "projects" else "folder"
            root_kind = f"repo_{top_section}_root"
            signals.append(f"repo_section:{inside_repo_rel[0]}")
        elif len(inside_repo_rel) == 2 and top_section in REPO_PROJECT_CONTAINERS and not name.startswith(".") and name_fold not in ARCHIVE_DIR_NAMES:
            if top_section == "projects":
                is_project_folder = True
                project_kind = "repo_project"
                signals.append(f"under_repo_Projects:{repo_prefix[-1]}")
            elif top_section == "processes":
                is_project_folder = True
                project_kind = "repo_process"
                signals.append(f"under_repo_Processes:{repo_prefix[-1]}")
            elif markers:
                is_project_folder = True
                project_kind = REPO_PROJECT_CONTAINERS[top_section]
                signals.append(f"under_repo_{inside_repo_rel[0]}:{repo_prefix[-1]}")

    # 2b. Check `Projects`, `Projects Everlasting`, and `Work` folder hierarchies (local or M365)
    lower_parts = [p.casefold() for p in norm_parts]

    if not is_project_folder and not inside_repo_rel and not in_archive and (location_kind or "").casefold() not in ("obsidian", "obsidian_vault"):
        # Locate last occurrence of `Projects`, `Projects Everlasting`, or `Work` whose ancestors are not dot-dirs,
        # archives, software/tools folders, notebooks, or bare year folders.
        def _valid_partition_root(idx: int) -> bool:
            if idx > 0 and (norm_parts[idx - 1].startswith(".") or _YEAR_DIR_RE.fullmatch(norm_parts[idx - 1])):
                return False
            return not any(p in NON_PARTITION_ANCESTORS_FOLD for p in lower_parts[:idx])

        proj_idx = next(
            (
                i
                for i in range(len(norm_parts) - 1, -1, -1)
                if norm_parts[i] in ("Projects", "Projects Everlasting")
                and _valid_partition_root(i)
            ),
            None,
        )
        work_idx = next(
            (
                i
                for i in range(len(norm_parts) - 1, -1, -1)
                if norm_parts[i] == "Work"
                and _valid_partition_root(i)
            ),
            None,
        )

        if proj_idx is not None:
            proj_root_name = lower_parts[proj_idx]
            rel_under_proj = norm_parts[proj_idx + 1 :]
            is_m365_or_od = (location_kind or "").casefold() in ("onedrive", "m365_onedrive", "sharepoint", "m365_sharepoint_drive") or any(
                "onedrive" in p for p in lower_parts[:proj_idx]
            )
            if not rel_under_proj:
                root_type = "projects"
                root_kind = "everlasting_root" if proj_root_name == "projects everlasting" else "projects_root"
                signals.append(f"root:{norm_parts[proj_idx]}")
            elif proj_root_name == "projects everlasting":
                if len(rel_under_proj) == 1 and not name.startswith(".") and name_fold not in ARCHIVE_DIR_NAMES:
                    is_project_folder = True
                    project_kind = "everlasting_project"
                    signals.append("under_projects_everlasting")
            elif len(rel_under_proj) == 1:
                if _MONTH_RE.fullmatch(name):
                    root_type = "folder"
                    root_kind = "partition"
                    signals.append(f"month_partition:{name}")
                elif name_fold in ARCHIVE_DIR_NAMES:
                    root_type = "folder"
                    root_kind = "archive_folder"
                    signals.append(f"archive_dir:{name}")
                elif not name.startswith("."):
                    if _LEADING_DATE_RE.match(name):
                        is_project_folder = True
                        project_kind = "onedrive_project" if is_m365_or_od else "dated_series"
                        signals.append("under_onedrive_projects" if is_m365_or_od else "dated_project_series")
                    elif is_m365_or_od:
                        is_project_folder = True
                        project_kind = "onedrive_project"
                        signals.append("under_onedrive_projects")
                    elif markers:
                        is_project_folder = True
                        project_kind = "marker_project"
                        signals.append("under_projects_with_markers")
            elif len(rel_under_proj) == 2 and not name.startswith(".") and name_fold not in ARCHIVE_DIR_NAMES:
                parent_seg = rel_under_proj[0]
                if _MONTH_RE.fullmatch(parent_seg):
                    is_project_folder = True
                    project_kind = "dated_project"
                    signals.append(f"under_projects_partition:{parent_seg}")
                elif _LEADING_DATE_RE.match(parent_seg):
                    is_project_folder = True
                    project_kind = "dated_project"
                    signals.append(f"under_dated_series:{parent_seg}")

        elif work_idx is not None:
            rel_under_work = norm_parts[work_idx + 1 :]
            if not rel_under_work:
                root_type = "work"
                root_kind = "work_root"
                signals.append("root:Work")
            elif len(rel_under_work) == 1 and _MONTH_RE.fullmatch(name):
                root_type = "folder"
                root_kind = "partition"
                signals.append(f"work_month_partition:{name}")
            elif len(rel_under_work) == 2 and _MONTH_RE.fullmatch(rel_under_work[0]) and _DAY_RE.fullmatch(name):
                root_type = "folder"
                root_kind = "partition"
                signals.append(f"work_day_partition:{rel_under_work[0]}/{name}")
            elif len(rel_under_work) == 3 and _MONTH_RE.fullmatch(rel_under_work[0]) and _DAY_RE.fullmatch(rel_under_work[1]) and not name.startswith("."):
                is_project_folder = True
                project_kind = "work_task"
                signals.append(f"under_work_partition:{rel_under_work[0]}/{rel_under_work[1]}")

    # 2c. Standalone project marker detection (e.g., SharePoint libraries, arbitrary folders)
    if not is_project_folder and not is_repo and not in_archive and markers and not name.startswith("."):
        if inside_repo_rel:
            # Inside a repo, only strong Alex spec/plan/godot/dbt markers promote nested folders
            if _has_strong_project_marker(markers) and len(inside_repo_rel) <= 2:
                is_project_folder = True
                project_kind = "marker_project"
        elif _has_strong_project_marker(markers) and not any(
            p.startswith(".") or p in NON_PROJECT_ANCESTORS_FOLD for p in lower_parts[:-1]
        ):
            is_project_folder = True
            project_kind = "marker_project"

    if markers:
        signals.extend(f"marker:{m}" for m in markers[:6])

    project_name: str | None = None
    date_prefix: str | None = None
    tags: tuple[str, ...] = ()
    if is_project_folder or is_repo:
        project_name, date_prefix, tags = extract_project_meta(name)

    if is_repo:
        final_type = "repo"
        final_kind = repo_kind or "git"
    elif is_project_folder:
        final_type = "project_folder"
        final_kind = project_kind
    elif root_type is not None:
        final_type = root_type
        final_kind = root_kind
    elif in_archive and name_fold in ARCHIVE_DIR_NAMES:
        final_type = "folder"
        final_kind = "archive_folder"
    else:
        final_type = "folder"
        final_kind = None

    return FolderIdentity(
        type=final_type,
        kind=final_kind,
        name=name,
        project_name=project_name,
        date_prefix=date_prefix,
        tags=tags,
        signals=tuple(dict.fromkeys(signals)),
        is_repo=is_repo,
        is_project_folder=is_project_folder,
        in_archive=in_archive,
        flags=base_flags,
        repo=repo_payload,
        project_markers=markers,
    )


def _valid_utc_ts(epoch_seconds: float | None) -> datetime | None:
    if epoch_seconds is None:
        return None
    try:
        dt = datetime.fromtimestamp(float(epoch_seconds), tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
    if (dt.year, dt.month, dt.day) in _PLACEHOLDER_DATES or dt.year <= 1980:
        return None
    return dt


def identify_local_folder(
    path: str | Path,
    *,
    root: str | Path | None = None,
    location_kind: str | None = None,
) -> FolderIdentity:
    """Identify a local directory by scanning its direct entries and reading `.git` metadata if present."""
    folder = Path(path).resolve()
    child_names: list[str] = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                child_names.append(entry.name)
    except OSError:
        pass

    git_info = read_git_metadata(folder) if any(c.casefold() == ".git" for c in child_names) else None

    # Find enclosing repo root if any ancestor has `.git`
    repo_root_parts: tuple[str, ...] | None = None
    stop_at = Path(root).resolve() if root is not None else None
    for ancestor in folder.parents:
        if os.path.lexists(ancestor / ".git"):
            repo_root_parts = ancestor.parts
            break
        if stop_at is not None and ancestor == stop_at:
            break

    return identify_folder(
        folder.parts,
        child_names,
        location_kind=location_kind,
        repo_root_parts=repo_root_parts,
        git_info=git_info,
    )


def scan_folder_tree(
    root: str | Path,
    *,
    max_depth: int = 3,
    location_kind: str | None = None,
    include_archive: bool = True,
) -> list[ScannedFolder]:
    """Scan a local directory tree for folders, repos, and project folders without deep code walks.

    Descent rules:
    - Never follows symlinks or junctions, and never enters ignored folders (`.git`, `node_modules`, `.venv`, etc.).
    - Inside an identified Git repo, descends only into `Repositories.md` containers (`Projects`, `Systems`, `Processes`, `Services`)
      to identify sub-projects inside the repo.
    - Inside `Projects`, `Work`, or `OneDrive` roots, descends through partitions and dated series up to `max_depth`.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"scan_folder_tree root is not a directory: {root_path}")

    results: list[ScannedFolder] = []

    def _visit(
        current: Path,
        rel_path: str,
        parent_rel: str | None,
        depth: int,
        enclosing_repo: tuple[str, ...] | None,
    ) -> None:
        child_dirs: list[os.DirEntry[str]] = []
        child_names: list[str] = []
        file_count = 0
        total_bytes = 0
        file_mtimes: list[datetime] = []

        try:
            with os.scandir(current) as it:
                for entry in it:
                    child_names.append(entry.name)
                    try:
                        if entry.is_symlink():
                            continue
                        is_dir = entry.is_dir(follow_symlinks=False)
                        if is_dir:
                            if entry.name.casefold() not in IGNORED_DIR_NAMES_FOLD:
                                child_dirs.append(entry)
                        elif entry.is_file(follow_symlinks=False):
                            if entry.name.endswith((".gppufs.sqlite", ".tmp", ".bak", ".swp")) or entry.name.startswith("~$"):
                                continue
                            st = entry.stat(follow_symlinks=False)
                            file_count += 1
                            total_bytes += st.st_size
                            if ts := _valid_utc_ts(st.st_mtime):
                                file_mtimes.append(ts)
                    except OSError:
                        continue
        except OSError:
            return

        git_info = read_git_metadata(current) if any(c.casefold() == ".git" for c in child_names) else None
        identity = identify_folder(
            current.parts,
            child_names,
            location_kind=location_kind,
            repo_root_parts=enclosing_repo,
            git_info=git_info,
        )
        if identity.type == "ignored":
            return
        if identity.in_archive and not include_archive:
            return

        try:
            st = current.stat(follow_symlinks=False)
            created_at = _valid_utc_ts(getattr(st, "st_birthtime", None))
            modified_at = _valid_utc_ts(st.st_mtime)
        except OSError:
            created_at = None
            modified_at = None

        span = Span(min(file_mtimes), max(file_mtimes)) if file_mtimes else (Span(ts=modified_at) if modified_at else None)

        results.append(
            ScannedFolder(
                path=current,
                rel_path=rel_path,
                parent_rel_path=parent_rel,
                identity=identity,
                files=file_count,
                folders=len(child_dirs),
                bytes=total_bytes,
                created_at=created_at,
                modified_at=modified_at,
                span=span,
                child_names=tuple(sorted(child_names, key=str.casefold)),
            )
        )

        if depth >= max_depth:
            return

        # Determine which child directories to descend into
        next_repo = current.parts if identity.is_repo else enclosing_repo
        sorted_dirs = sorted(child_dirs, key=lambda e: e.name.casefold())

        if identity.is_repo:
            # Inside a Git repo: descend only into Repositories.md containers to locate repo sub-projects
            for entry in sorted_dirs:
                if entry.name.casefold() in REPO_PROJECT_CONTAINERS:
                    child_rel = f"{rel_path}/{entry.name}".lstrip("/")
                    _visit(Path(entry.path), child_rel, rel_path, depth + 1, next_repo)
            return

        if enclosing_repo is not None and current.name.casefold() in REPO_PROJECT_CONTAINERS:
            # Inside <repo>/{Projects,Systems,Processes,Services}: scan direct children only (no deeper)
            for entry in sorted_dirs:
                child_rel = f"{rel_path}/{entry.name}".lstrip("/")
                _visit(Path(entry.path), child_rel, rel_path, max_depth, next_repo)
            return

        if identity.type == "project_folder" and identity.kind not in ("dated_series",):
            # Leaf project folder: check only if a direct child is a nested git repo or strong project
            return

        for entry in sorted_dirs:
            if entry.is_junction() if hasattr(entry, "is_junction") else Path(entry.path).is_junction():
                continue
            child_rel = f"{rel_path}/{entry.name}".lstrip("/")
            _visit(Path(entry.path), child_rel, rel_path, depth + 1, next_repo)

    _visit(root_path, "", None, 0, None)
    return results


def m365_drive_uri(
    tenant: str,
    site_web_url: str,
    drive_name: str,
    rel_path: str = "",
    *,
    drive_web_url: str | None = None,
) -> str:
    """Build canonical M365 SharePoint/OneDrive URI matching `Locations to index.md`.

    Grammar:
        `m365://<tenant>/sharepoint[/<site_path>]/files/<drive_slug>[/<rel_path>]`

    Examples:
        `m365://karelin/sharepoint/personal/alex_karelin_com/files/Documents`
        `m365://karelin/sharepoint/teams/Alex/files/Finance`
        `m365://karelin/sharepoint/files/Library`
        `m365://karelin/sharepoint/sites/Suntrust/files/Discovery/2026`
    """
    tenant_clean = tenant.strip().lower()
    if not tenant_clean:
        raise ValueError("tenant must not be empty")

    site_parsed = urlsplit(site_web_url.strip()) if site_web_url else urlsplit("")
    site_path = unquote(site_parsed.path).strip("/")

    drive_slug = ""
    if drive_web_url:
        drive_parsed = urlsplit(drive_web_url.strip())
        drive_path = unquote(drive_parsed.path).strip("/")
        if site_path and drive_path.casefold().startswith(site_path.casefold() + "/"):
            drive_slug = drive_path[len(site_path) + 1 :].strip("/")
        elif drive_path:
            # Handle personal OneDrive where site_web_url may be empty or differ slightly
            if not site_path and "/" in drive_path:
                site_path, _, drive_slug = drive_path.rpartition("/")
            else:
                drive_slug = drive_path.rsplit("/", 1)[-1]
    if not drive_slug:
        drive_slug = drive_name.strip().strip("/")
    if not drive_slug:
        raise ValueError("drive_name or drive_web_url is required to build m365 URI")

    parts = [f"m365://{tenant_clean}", "sharepoint"]
    if site_path:
        parts.append(site_path)
    parts.append("files")
    parts.append(drive_slug)
    clean_rel = rel_path.replace("\\", "/").strip("/")
    if clean_rel:
        parts.append(clean_rel)
    return "/".join(parts)


@dataclass(frozen=True)
class SessionObservation:
    """One identified session extracted from a transcript file or conversation export."""

    uid: str
    harness: str | None = None
    raw_uid: str | None = None
    uid_alias: str | None = None
    parent_uid: str | None = None
    subagent: bool = False
    sidechain_only: bool = False
    title: str | None = None
    topic: str | None = None
    display_name: str | None = None
    cwd: str | None = None
    models: tuple[str, ...] = ()
    turns: int | None = None
    messages: int | None = None
    human: int | None = None
    span_start: datetime | None = None
    span_end: datetime | None = None
    normalized_name: str | None = None
    content_hash: str | None = None
    identification_mode: str = "parsed"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "uid": self.uid,
            "subagent": self.subagent,
            "sidechain_only": self.sidechain_only,
            "identification_mode": self.identification_mode,
        }
        if self.harness:
            payload["harness"] = self.harness
        if self.raw_uid:
            payload["raw_uid"] = self.raw_uid
        if self.uid_alias:
            payload["uid_alias"] = self.uid_alias
        if self.parent_uid:
            payload["parent_uid"] = self.parent_uid
        if self.title:
            payload["title"] = self.title
        if self.topic:
            payload["topic"] = self.topic
        if self.display_name:
            payload["display_name"] = self.display_name
        if self.cwd:
            payload["cwd"] = self.cwd
        if self.models:
            payload["models"] = list(self.models)
        if self.turns is not None:
            payload["turns"] = self.turns
        if self.messages is not None:
            payload["messages"] = self.messages
        if self.human is not None:
            payload["human"] = self.human
        if self.span_start is not None:
            payload["span_start"] = self.span_start.astimezone(UTC).isoformat()
        if self.span_end is not None:
            payload["span_end"] = self.span_end.astimezone(UTC).isoformat()
        if self.normalized_name:
            payload["normalized_name"] = self.normalized_name
        if self.content_hash:
            payload["content_hash"] = self.content_hash
        return payload


@dataclass(frozen=True)
class SessionFileIdentity:
    """Deterministic classification result for a session transcript or conversation export file."""

    file_type: str  # 'session' | 'export'
    harness: str | None = None
    name: str = ""
    identification_mode: str = "parsed"  # 'parsed' | 'path_only'
    signals: tuple[str, ...] = ()
    sessions: tuple[SessionObservation, ...] = ()
    in_archive: bool = False
    flags: Flags = Flags.NONE
    line_count: int = 0
    file_size: int | None = None

    @property
    def primary(self) -> SessionObservation | None:
        return self.sessions[0] if self.sessions else None

    def to_data(self) -> dict[str, Any]:
        """Serialize operational session-file metadata for LD 0.4.1 `fs.files.data`."""
        payload: dict[str, Any] = {
            "is_folder": False,
            "is_session_file": True,
            "identification_mode": self.identification_mode,
            "in_archive": self.in_archive,
            "signals": list(self.signals),
            "sessions_count": len(self.sessions),
        }
        if self.harness:
            payload["harness"] = self.harness
        if self.line_count:
            payload["line_count"] = self.line_count
        if self.file_size is not None:
            payload["size"] = self.file_size
        if len(self.sessions) == 1:
            obs = self.sessions[0]
            payload["session_uid"] = obs.uid
            if obs.parent_uid:
                payload["parent_uid"] = obs.parent_uid
            payload["subagent"] = obs.subagent
            if obs.title:
                payload["title"] = obs.title
            if obs.topic:
                payload["topic"] = obs.topic
            if obs.cwd:
                payload["cwd"] = obs.cwd
            if obs.models:
                payload["models"] = list(obs.models)
            if obs.turns is not None:
                payload["turns"] = obs.turns
            if obs.normalized_name:
                payload["normalized_name"] = obs.normalized_name
        if self.sessions:
            payload["sessions"] = [obs.to_dict() for obs in self.sessions]
        return payload


@dataclass(frozen=True)
class ScannedSessionFile:
    """One local session transcript or export file scanned with `SessionFileIdentity`."""

    path: Path
    rel_path: str
    parent_rel_path: str | None
    identity: SessionFileIdentity
    size: int = 0
    created_at: datetime | None = None
    modified_at: datetime | None = None
    span: Span | None = None
    is_offline: bool = False


def is_candidate_session_filename(name: str) -> bool:
    """Fast filename filter for potential session transcripts or conversation exports."""
    low = name.strip().casefold()
    if not low or low in SESSION_IGNORED_FILENAMES:
        return False
    return low.endswith(".jsonl") or bool(_EXPORT_FILE_RE.fullmatch(low))


def _is_in_session_skip_dir(parts: Sequence[str]) -> bool:
    for seg in parts:
        if seg.casefold() in SESSION_SKIP_DIRS:
            return True
    return False


def identify_session_path(
    parts: Sequence[str],
    name: str | None = None,
    *,
    location_kind: str | None = None,
    is_offline: bool = False,
) -> SessionFileIdentity | None:
    """Identify a session transcript or export file from path segments and filename alone (zero disk I/O).

    Works identically for M365 Graph drive items, SMB listings, and offline OneDrive placeholders.
    """
    from ..sessions.registry import cwd_from_path, normalize_session_uid

    norm_parts = _normalize_parts(parts)
    if name is not None:
        fname = name.strip()
        dir_parts = norm_parts[:-1] if (norm_parts and norm_parts[-1] == fname) else norm_parts
    elif norm_parts:
        fname = norm_parts[-1]
        dir_parts = norm_parts[:-1]
    else:
        return None

    if not is_candidate_session_filename(fname):
        return None
    if _is_in_session_skip_dir(dir_parts):
        return None

    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in dir_parts)
    flags = Flags.RO if in_archive else Flags.NONE
    fname_fold = fname.casefold()
    dir_lower = [p.casefold() for p in dir_parts]
    joined = "/".join((*dir_parts, fname))
    path_cwd = cwd_from_path(joined)

    # 1. Conversation exports (`conversations.json`, `conversations-000.json`)
    if _EXPORT_FILE_RE.fullmatch(fname_fold):
        return SessionFileIdentity(
            file_type="export",
            harness=None,
            name=fname,
            identification_mode="path_only",
            signals=("path:session_export",),
            sessions=(),
            in_archive=in_archive,
            flags=flags,
        )

    # 2. Antigravity transcript inside `brain/<uuid>/.system_generated/logs/transcript[_full].jsonl`
    if fname_fold in _AGY_TRANSCRIPT_FILES:
        for idx in range(len(dir_parts) - 1, 0, -1):
            if dir_lower[idx - 1] == "brain" and _UUID_RE.fullmatch(dir_parts[idx]):
                uid = dir_parts[idx].casefold()
                obs = SessionObservation(
                    uid=uid,
                    harness="agy",
                    raw_uid=dir_parts[idx],
                    display_name=uid,
                    cwd=path_cwd,
                    identification_mode="path_only",
                )
                return SessionFileIdentity(
                    file_type="session",
                    harness="agy",
                    name=fname,
                    identification_mode="path_only",
                    signals=("path:agy_brain_transcript",),
                    sessions=(obs,),
                    in_archive=in_archive,
                    flags=flags,
                )

    # 3. Codex rollout file (`rollout-YYYY-MM-DDTHH-MM-SS-<uuid>.jsonl`)
    if m := _ROLLOUT_RE.fullmatch(fname):
        uid = m.group("uid").casefold()
        obs = SessionObservation(
            uid=uid,
            harness="cx",
            raw_uid=m.group("uid"),
            display_name=uid,
            cwd=path_cwd,
            identification_mode="path_only",
        )
        return SessionFileIdentity(
            file_type="session",
            harness="cx",
            name=fname,
            identification_mode="path_only",
            signals=("path:codex_rollout",),
            sessions=(obs,),
            in_archive=in_archive,
            flags=flags,
        )

    # 4. Prefixed session file (`cc-<uuid>.jsonl`, `cx-<uuid>.jsonl`)
    if m := _PREFIXED_SESSION_FILE_RE.fullmatch(fname):
        harness = m.group("harness").casefold()
        raw_stem = fname.rsplit(".", 1)[0]
        uid, parent_uid, subagent, alias = normalize_session_uid(raw_stem)
        if uid:
            obs = SessionObservation(
                uid=uid,
                harness=harness,
                raw_uid=raw_stem,
                uid_alias=alias,
                parent_uid=parent_uid,
                subagent=subagent,
                display_name=uid,
                cwd=path_cwd,
                identification_mode="path_only",
            )
            return SessionFileIdentity(
                file_type="session",
                harness=harness,
                name=fname,
                identification_mode="path_only",
                signals=(f"path:prefixed_{harness}_session",),
                sessions=(obs,),
                in_archive=in_archive,
                flags=flags,
            )

    # 5. Claude Code subagent transcript (`agent-<id>.jsonl`)
    if m := _AGENT_FILE_RE.fullmatch(fname):
        raw_stem = fname.rsplit(".", 1)[0]
        uid, _, _, alias = normalize_session_uid(raw_stem)
        parent_uid = next((p.casefold() for p in reversed(dir_parts) if _UUID_RE.fullmatch(p)), None)
        if uid:
            obs = SessionObservation(
                uid=uid,
                harness="cc",
                raw_uid=raw_stem,
                uid_alias=alias,
                parent_uid=parent_uid,
                subagent=True,
                display_name=uid,
                cwd=path_cwd,
                identification_mode="path_only",
            )
            return SessionFileIdentity(
                file_type="session",
                harness="cc",
                name=fname,
                identification_mode="path_only",
                signals=("path:claude_subagent",),
                sessions=(obs,),
                in_archive=in_archive,
                flags=flags,
            )

    # 6. Gemini CLI chat log (`session-YYYY-MM-DDT...jsonl`)
    if _GEMINI_CHAT_FILE_RE.fullmatch(fname):
        return SessionFileIdentity(
            file_type="session",
            harness="gemini",
            name=fname,
            identification_mode="path_only",
            signals=("path:gemini_chat",),
            sessions=(),
            in_archive=in_archive,
            flags=flags,
        )

    # 7. Bare `<uuid>.jsonl` inside a recognized session container directory
    stem = fname[:-6] if fname_fold.endswith(".jsonl") else ""
    if _UUID_RE.fullmatch(stem):
        container_hit: tuple[str, str | None] | None = None
        for seg in reversed(dir_lower):
            if seg in SESSION_CONTAINER_HINTS:
                container_hit = (seg, SESSION_CONTAINER_HINTS[seg])
                break
        if container_hit is not None:
            seg_name, inferred_harness = container_hit
            uid = stem.casefold()
            obs = SessionObservation(
                uid=uid,
                harness=inferred_harness,
                raw_uid=stem,
                display_name=uid,
                cwd=path_cwd,
                identification_mode="path_only",
            )
            return SessionFileIdentity(
                file_type="session",
                harness=inferred_harness,
                name=fname,
                identification_mode="path_only",
                signals=(f"path:uuid_in_{seg_name}",),
                sessions=(obs,),
                in_archive=in_archive,
                flags=flags,
            )

    return None


def _is_offline_stat(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & WINDOWS_OFFLINE_ATTRS)


def _export_harness_slug(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.strip().casefold()
    if low == "claude":
        return "claude_ai"
    return low


def identify_local_session_file(
    path: str | Path,
    *,
    location_kind: str | None = None,
    allow_parse: bool = True,
) -> SessionFileIdentity | None:
    """Identify a local session transcript or conversation export without hydrating offline cloud placeholders."""
    from ..sessions.registry import normalize_session_uid, parse_session_file, valid_session_time
    from .handlers import ExportHandler, SessionHandler

    fp = Path(path)
    if not is_candidate_session_filename(fp.name):
        return None
    try:
        if fp.is_symlink():
            return None
        st = fp.stat(follow_symlinks=False)
    except OSError:
        return None
    if st.st_size <= 0:
        return None

    abs_fp = fp.absolute()
    if _is_in_session_skip_dir(abs_fp.parts[:-1]):
        return None

    is_offline = _is_offline_stat(st)
    if is_offline or not allow_parse:
        ident = identify_session_path(abs_fp.parts, abs_fp.name, location_kind=location_kind, is_offline=is_offline)
        if ident is None:
            return None
        return SessionFileIdentity(
            file_type=ident.file_type,
            harness=ident.harness,
            name=ident.name,
            identification_mode=ident.identification_mode,
            signals=ident.signals,
            sessions=ident.sessions,
            in_archive=ident.in_archive,
            flags=ident.flags,
            line_count=0,
            file_size=int(st.st_size),
        )

    in_archive = any(p.casefold() in ARCHIVE_DIR_NAMES for p in abs_fp.parts[:-1])
    flags = Flags.RO if in_archive else Flags.NONE
    fname_fold = abs_fp.name.casefold()

    # 1. Conversation export files (`conversations.json`, `conversations-*.json`)
    if _EXPORT_FILE_RE.fullmatch(fname_fold):
        try:
            exported = list(ExportHandler.sessions(abs_fp))
        except Exception:
            return None
        if not exported:
            return None
        harness = _export_harness_slug(exported[0].type)
        obs_list: list[SessionObservation] = []
        for sess in exported:
            uid, comp_parent, comp_sub, uid_alias = normalize_session_uid(sess.uid)
            if not uid:
                continue
            s_start = valid_session_time(sess.span.start) if sess.span else valid_session_time(sess.created)
            s_end = valid_session_time(sess.span.end) if sess.span else valid_session_time(sess.updated)
            obs_list.append(
                SessionObservation(
                    uid=uid,
                    harness=_export_harness_slug(sess.type) or harness,
                    raw_uid=sess.uid,
                    uid_alias=uid_alias,
                    parent_uid=comp_parent,
                    subagent=comp_sub,
                    title=sess.data.get("title"),
                    topic=sess.data.get("topic"),
                    display_name=sess.name or uid,
                    models=tuple(str(m) for m in (sess.data.get("models") or ()) if m),
                    turns=int(sess.data["turns"]) if sess.data.get("turns") is not None else None,
                    span_start=s_start,
                    span_end=s_end,
                    normalized_name=sess.data.get("normalized_name"),
                    identification_mode="parsed",
                )
            )
        if not obs_list:
            return None
        return SessionFileIdentity(
            file_type="export",
            harness=harness,
            name=abs_fp.name,
            identification_mode="parsed",
            signals=(f"content:export:{harness}",),
            sessions=tuple(obs_list),
            in_archive=in_archive,
            flags=flags,
            line_count=len(obs_list),
            file_size=int(st.st_size),
        )

    # 2. Native JSONL session transcripts (content sniffed first via SessionHandler.sniff)
    if fname_fold.endswith(".jsonl"):
        try:
            sniffed = SessionHandler.sniff(abs_fp)
        except OSError:
            return None
        if not sniffed:
            return None
        try:
            parsed = parse_session_file(abs_fp, harness=sniffed, strict=False)
        except OSError:
            return None
        if not parsed.harness or not parsed.uid:
            return None
        obs = SessionObservation(
            uid=parsed.uid,
            harness=parsed.harness,
            raw_uid=parsed.raw_uid,
            uid_alias=parsed.uid_alias,
            parent_uid=parsed.parent_uid,
            subagent=parsed.subagent,
            sidechain_only=parsed.sidechain_only,
            title=parsed.title,
            topic=parsed.topic,
            display_name=parsed.display_name or parsed.uid,
            cwd=parsed.cwd,
            models=parsed.models,
            turns=parsed.turns,
            messages=parsed.line_count,
            human=len(parsed.human_messages),
            span_start=parsed.span_start,
            span_end=parsed.span_end,
            normalized_name=parsed.normalized_name or None,
            content_hash=parsed.content_hash,
            identification_mode="parsed",
        )
        return SessionFileIdentity(
            file_type="session",
            harness=parsed.harness,
            name=abs_fp.name,
            identification_mode="parsed",
            signals=(f"content:sniff:{parsed.harness}",),
            sessions=(obs,),
            in_archive=in_archive,
            flags=flags,
            line_count=parsed.line_count,
            file_size=parsed.file_size,
        )

    return None


def scan_session_files(
    root: str | Path,
    *,
    max_depth: int = 8,
    location_kind: str | None = None,
    include_archive: bool = True,
    max_files: int = 0,
) -> list[ScannedSessionFile]:
    """Walk a local directory tree and identify session transcripts and conversation exports.

    Never follows symlinks/junctions, skips ignored/chunk directories, and never opens offline cloud placeholders.
    """
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"scan_session_files root is not a directory: {root_path}")

    results: list[ScannedSessionFile] = []

    def _walk(current: Path, rel_dir: str, depth: int) -> None:
        if max_files > 0 and len(results) >= max_files:
            return
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name.casefold())
        except OSError:
            return

        subdirs: list[os.DirEntry[str]] = []
        for entry in entries:
            if max_files > 0 and len(results) >= max_files:
                return
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    low = entry.name.casefold()
                    if low in SESSION_SKIP_DIRS:
                        continue
                    if not include_archive and low in ARCHIVE_DIR_NAMES:
                        continue
                    if entry.is_junction() if hasattr(entry, "is_junction") else Path(entry.path).is_junction():
                        continue
                    if depth < max_depth:
                        subdirs.append(entry)
                elif entry.is_file(follow_symlinks=False):
                    if not is_candidate_session_filename(entry.name):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if st.st_size <= 0:
                        continue
                    fp = Path(entry.path)
                    identity = identify_local_session_file(fp, location_kind=location_kind)
                    if identity is None:
                        continue
                    if identity.in_archive and not include_archive:
                        continue
                    created_at = _valid_utc_ts(getattr(st, "st_birthtime", None))
                    modified_at = _valid_utc_ts(st.st_mtime)
                    starts = [o.span_start for o in identity.sessions if o.span_start is not None]
                    ends = [o.span_end for o in identity.sessions if o.span_end is not None]
                    if starts or ends:
                        lo = min(starts) if starts else min(ends)
                        hi = max(ends) if ends else max(starts)
                        span = Span(lo, max(lo, hi))
                    elif modified_at is not None:
                        span = Span(ts=modified_at)
                    else:
                        span = None
                    rel_path = f"{rel_dir}/{entry.name}".lstrip("/")
                    results.append(
                        ScannedSessionFile(
                            path=fp,
                            rel_path=rel_path,
                            parent_rel_path=rel_dir or None,
                            identity=identity,
                            size=int(st.st_size),
                            created_at=created_at,
                            modified_at=modified_at,
                            span=span,
                            is_offline=_is_offline_stat(st),
                        )
                    )
            except OSError:
                continue

        for entry in subdirs:
            if max_files > 0 and len(results) >= max_files:
                return
            next_rel = f"{rel_dir}/{entry.name}".lstrip("/")
            _walk(Path(entry.path), next_rel, depth + 1)

    _walk(root_path, "", 0)
    return results
