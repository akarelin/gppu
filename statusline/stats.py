"""Git status of the working directory, for the status line."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

GIT_TIMEOUT = 0.8
_REMOTE_SECTION_RE = re.compile(r'^\[\s*remote\s+"([^"]+)"\s*\]$', re.IGNORECASE)
_INLINE_COMMENT_RE = re.compile(r"\s+[#;]")


def _run(args: list[str], cwd: str | None = None, timeout: float = GIT_TIMEOUT) -> tuple[bool, str]:
    """Run a fast git subprocess; returns (ok, stdout)."""
    import subprocess
    try:
        r = subprocess.run(args, capture_output=True, text=True, cwd=cwd, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"statusline: git did not answer ({' '.join(args)}): {e}", file=sys.stderr)
        return False, ""
    if r.returncode != 0:
        return False, ""
    return True, r.stdout


def _locate_git(cwd: str) -> tuple[Path | None, Path | None, Path | None]:
    """Walk up from cwd to resolve (toplevel, gitdir, commondir) without spawning git."""
    try:
        cur = Path(cwd).resolve()
    except OSError:
        cur = Path(cwd)
    if cur.is_file():
        cur = cur.parent
    for d in (cur, *cur.parents):
        dot_git = d / ".git"
        if dot_git.is_dir():
            return d, dot_git, dot_git
        if dot_git.is_file():
            try:
                lines = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return d, None, None
            if not lines:
                return d, None, None
            first = lines[0].strip()
            if not first.lower().startswith("gitdir:"):
                return d, None, None
            raw_gd = first.split(":", 1)[1].strip()
            gd = Path(raw_gd)
            if not gd.is_absolute():
                gd = (d / gd).resolve()
            commondir = gd
            cd_file = gd / "commondir"
            if cd_file.is_file():
                try:
                    raw_cd = cd_file.read_text(encoding="utf-8", errors="replace").strip()
                    if raw_cd:
                        cd_path = Path(raw_cd)
                        commondir = cd_path if cd_path.is_absolute() else (gd / cd_path).resolve()
                except OSError:
                    pass
            return d, gd, commondir
    return None, None, None


def _normalize_remote_url(url: str) -> str:
    if ":" in url and "@" in url:
        url = url.split(":")[-1]
    elif "://" in url:
        url = "/".join(url.split("/")[-2:])
    return url.removesuffix(".git")


def _parse_remotes(config_path: Path) -> list[tuple[str, str]]:
    """Read fetch remote URLs directly from .git/config."""
    if not config_path.is_file():
        return []
    try:
        text = config_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    remotes: dict[str, str] = {}
    current_remote: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            m = _REMOTE_SECTION_RE.match(line)
            current_remote = m.group(1) if m else None
            continue
        if current_remote is not None and "=" in line:
            key, val = line.split("=", 1)
            if key.strip().lower() == "url":
                url = val.strip()
                if len(url) >= 2 and url[0] == '"' and url[-1] == '"':
                    url = url[1:-1]
                else:
                    url = _INLINE_COMMENT_RE.split(url, maxsplit=1)[0].strip()
                if current_remote not in remotes and url:
                    remotes[current_remote] = _normalize_remote_url(url)
    return list(remotes.items())


def _count_stash(commondir: Path | None, cwd: str) -> int:
    """Count stashes from .git/logs/refs/stash without spawning git unless reflog is absent."""
    if commondir is not None:
        stash_log = commondir / "logs" / "refs" / "stash"
        if stash_log.is_file():
            try:
                return sum(1 for line in stash_log.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())
            except OSError:
                pass
        if not (commondir / "refs" / "stash").is_file():
            return 0
    ok, out = _run(["git", "--no-optional-locks", "-C", cwd, "stash", "list"])
    return len(out.splitlines()) if ok and out.strip() else 0


def git_info(cwd: str) -> dict[str, Any]:
    """Collect git status for a working directory using at most one fast git status call.

    Returns dict with: branch, dirty, stash, ahead, behind, repo_name, remotes.
    """
    info: dict[str, Any] = {
        "branch": "",
        "dirty": False,
        "stash": 0,
        "ahead": 0,
        "behind": 0,
        "repo_name": "",
        "remotes": [],
    }
    if not cwd:
        return info

    toplevel, _gitdir, commondir = _locate_git(cwd)
    if toplevel is None and not os.environ.get("GIT_DIR"):
        return info

    if toplevel is not None:
        info["repo_name"] = toplevel.name
        info["repo_root"] = str(toplevel)
    if commondir is not None:
        info["remotes"] = _parse_remotes(commondir / "config")
    info["stash"] = _count_stash(commondir, cwd)

    ok, status_out = _run(["git", "--no-optional-locks", "-C", cwd, "status", "--porcelain=v2", "--branch", "-uno"])
    if not ok:
        return info

    oid = ""
    detached = False
    for line in status_out.splitlines():
        if not line:
            continue
        if line.startswith("# "):
            parts = line.split()
            if len(parts) >= 3 and parts[1] == "branch.oid":
                oid = parts[2]
            elif len(parts) >= 3 and parts[1] == "branch.head":
                if parts[2] == "(detached)":
                    detached = True
                else:
                    info["branch"] = parts[2]
            elif len(parts) >= 4 and parts[1] == "branch.ab":
                try:
                    info["ahead"] = int(parts[2].lstrip("+"))
                    info["behind"] = abs(int(parts[3]))
                except ValueError:
                    pass
        else:
            info["dirty"] = True

    if detached and not info["branch"] and oid and oid != "(initial)":
        info["branch"] = oid[:7]

    return info
