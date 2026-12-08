"""Tests for source-agnostic folder identification in `gppu.fs.identify`."""

from __future__ import annotations

from pathlib import Path

from gppu import Flags
from gppu.fs.identify import (
    extract_project_meta,
    identify_folder,
    identify_local_folder,
    m365_drive_uri,
    normalize_remote_slug,
    read_git_metadata,
    scan_folder_tree,
)


class TestNormalizeRemoteSlugAndGitMetadata:
    def test_normalize_remote_slug_ssh_and_https(self):
        assert normalize_remote_slug("git@github.com:akarelin/CRAP.git") == "github.com/akarelin/CRAP"
        assert normalize_remote_slug("https://github.com/akarelin/gppu.git") == "github.com/akarelin/gppu"
        assert normalize_remote_slug("ssh://git@github.com/akarelin/RAN") == "github.com/akarelin/RAN"
        assert normalize_remote_slug("") is None
        assert normalize_remote_slug(None) is None

    def test_read_git_metadata_normal_worktree_and_malformed(self, tmp_path: Path):
        repo = tmp_path / "CRAP"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
        (repo / ".git" / "config").write_text(
            '[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n\turl = git@github.com:akarelin/CRAP.git\n',
            encoding="utf-8",
        )
        (repo / "Projects").mkdir()
        (repo / "docs").mkdir()

        meta = read_git_metadata(repo)
        assert meta is not None
        assert meta["is_worktree"] is False
        assert meta["branch"] == "master"
        assert meta["remote_slug"] == "github.com/akarelin/CRAP"
        assert meta["remotes"] == {"origin": "git@github.com:akarelin/CRAP.git"}
        assert meta["special_folders"] == ["Projects", "docs"]

        # Worktree `.git` file pointing to gitdir + commondir
        common = tmp_path / "main-git"
        wt_gitdir = common / "worktrees" / "wt1"
        wt_gitdir.mkdir(parents=True)
        (common / "config").write_text('[remote "origin"]\n\turl = https://github.com/akarelin/RAN.git\n', encoding="utf-8")
        (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
        (wt_gitdir / "HEAD").write_text("0123456789abcdef\n", encoding="utf-8")

        wt = tmp_path / "RAN-wt"
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")
        wt_meta = read_git_metadata(wt)
        assert wt_meta is not None
        assert wt_meta["is_worktree"] is True
        assert wt_meta["head"] == "0123456789abcdef"
        assert wt_meta["remote_slug"] == "github.com/akarelin/RAN"

        # Malformed `.git/config` must not crash
        broken = tmp_path / "broken"
        (broken / ".git").mkdir(parents=True)
        (broken / ".git" / "config").write_text("not visited", encoding="utf-8")
        broken_meta = read_git_metadata(broken)
        assert broken_meta is not None
        assert broken_meta["remotes"] == {}


class TestExtractProjectMetaAndIdentifyFolder:
    def test_extract_project_meta_dates_and_tags(self):
        assert extract_project_meta("260906 #Creative #Video Tiger Walkby") == (
            "Tiger Walkby",
            "260906",
            ("creative", "video"),
        )
        assert extract_project_meta("2026-10 tiger.karel.in") == (
            "tiger.karel.in",
            "2026-10",
            (),
        )

    def test_identify_folder_all_structural_classes(self):
        # 1. Git repo inside Dev
        repo = identify_folder(("Dev", "CRAP"), [".git", "Projects", "docs"])
        assert repo.type == "repo"
        assert repo.kind == "git"
        assert repo.is_repo is True
        assert repo.is_project_folder is False

        # 2. Git repo inside Projects/<MM> carries dual project flag
        dual = identify_folder(("Projects", "12", "Fallout Brotherhood of Steel 2"), [".git", "README.md"])
        assert dual.type == "repo"
        assert dual.is_repo is True
        assert dual.is_project_folder is True
        assert "under_projects_partition:12" in dual.signals

        # 3. Repo sub-project container (<repo>/Projects/<name>)
        sub = identify_folder(
            ("Dev", "CRAP", "Projects", "Dagster26"),
            ["pyproject.toml", "PLAN_DAGSTER26.md"],
            repo_root_parts=("Dev", "CRAP"),
        )
        assert sub.type == "project_folder"
        assert sub.kind == "repo_project"
        assert "under_repo_Projects:CRAP" in sub.signals
        assert "PLAN_DAGSTER26.md" in sub.project_markers

        # 4. Projects/<MM>/<project> and dated series
        monthly = identify_folder(("Projects", "12", "Lattice Run"), ["notes.md"])
        assert (monthly.type, monthly.kind) == ("project_folder", "dated_project")

        dated = identify_folder(("Projects", "2026-10 tiger.karel.in"), ["index.html"])
        assert (dated.type, dated.kind) == ("project_folder", "dated_series")

        # 5. OneDrive Projects & Projects Everlasting (same engine over Graph paths!)
        od_proj = identify_folder(
            ("Projects", "260313 Aillia (VIardo)"),
            ["Brief.docx"],
            location_kind="m365_onedrive",
        )
        assert (od_proj.type, od_proj.kind) == ("project_folder", "onedrive_project")

        ever = identify_folder(
            ("Projects Everlasting", "Creekview Foundation"),
            ["Bylaws.pdf"],
            location_kind="m365_onedrive",
        )
        assert (ever.type, ever.kind) == ("project_folder", "everlasting_project")

        # 6. Work/<MM>/<DD>/<task>
        work = identify_folder(("Work", "12", "08", "d26-fs"), ["summary.md"])
        assert (work.type, work.kind) == ("project_folder", "work_task")

        # 7. Marker-only project outside known roots
        marker = identify_folder(("Shared", "ClientX", "WidgetApp"), ["PLAN_WIDGET.md", "pyproject.toml"])
        assert (marker.type, marker.kind) == ("project_folder", "marker_project")

        # 8. Archive and ignored flags
        arch = identify_folder(("Projects", "archive_us"), [])
        assert arch.flags & Flags.RO
        assert arch.kind == "archive_folder"

        ign = identify_folder(("Dev", "CRAP", "node_modules"), [])
        assert ign.flags & Flags.HIDDEN
        assert ign.kind == "ignored"

        # 9. Dot-folder `.claude/projects` must NOT be misclassified as Projects container
        claude_projects = identify_folder((".claude", "projects"), ["session.jsonl"])
        assert claude_projects.type == "folder"
        claude_child = identify_folder((".claude", "projects", "D--Dev"), ["a.jsonl"])
        assert claude_child.type == "folder"

    def test_scan_folder_tree_and_local_repo_subprojects(self, tmp_path: Path):
        dev = tmp_path / "Dev"
        repo = dev / "CRAP"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
        (repo / ".git" / "config").write_text(
            '[remote "origin"]\n\turl = git@github.com:akarelin/CRAP.git\n',
            encoding="utf-8",
        )
        (repo / "Projects" / "Dagster26").mkdir(parents=True)
        (repo / "Projects" / "Dagster26" / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        (repo / "node_modules" / "pkg").mkdir(parents=True)

        scanned = scan_folder_tree(dev, max_depth=3)
        by_rel = {item.rel_path: item for item in scanned}

        assert "CRAP" in by_rel
        assert by_rel["CRAP"].identity.type == "repo"
        assert by_rel["CRAP"].identity.repo["remote_slug"] == "github.com/akarelin/CRAP"
        assert by_rel["CRAP/Projects/Dagster26"].identity.type == "project_folder"
        assert by_rel["CRAP/Projects/Dagster26"].identity.kind == "repo_project"
        # Ignored directories are not descended into
        assert "CRAP/node_modules" not in by_rel
        assert "CRAP/.git" not in by_rel

        direct = identify_local_folder(repo)
        assert direct.type == "repo"


class TestM365DriveUri:
    def test_matches_locations_to_index_canonical_grammar(self):
        assert (
            m365_drive_uri(
                "karelin",
                "https://karelin-my.sharepoint.com/personal/alex_karelin_com",
                "OneDrive",
                drive_web_url="https://karelin-my.sharepoint.com/personal/alex_karelin_com/Documents",
            )
            == "m365://karelin/sharepoint/personal/alex_karelin_com/files/Documents"
        )
        assert (
            m365_drive_uri(
                "karelin",
                "https://karelin.sharepoint.com/teams/Alex",
                "Documents",
                drive_web_url="https://karelin.sharepoint.com/teams/Alex/Shared%20Documents",
            )
            == "m365://karelin/sharepoint/teams/Alex/files/Shared Documents"
        )
        assert (
            m365_drive_uri(
                "karelin",
                "https://karelin.sharepoint.com",
                "Library",
                drive_web_url="https://karelin.sharepoint.com/Library",
                rel_path="Books/Tech",
            )
            == "m365://karelin/sharepoint/files/Library/Books/Tech"
        )
