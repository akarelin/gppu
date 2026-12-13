"""Tests for source-agnostic folder identification in `gppu.fs.identify`."""

from __future__ import annotations

from pathlib import Path

from gppu import Flags
from gppu.fs.identify import (
    extract_project_meta,
    identify_folder,
    identify_local_folder,
    identify_local_session_file,
    identify_session_path,
    m365_drive_uri,
    normalize_remote_slug,
    read_git_metadata,
    read_git_status,
    scan_folder_tree,
    scan_session_files,
    short_remote_slug,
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

    def test_read_git_status_upstream_uncommitted_and_unpushed(self, tmp_path: Path):
        import subprocess

        assert short_remote_slug("github.com/akarelin/CRAP") == "akarelin/CRAP"
        assert short_remote_slug("git@github.com:akarelin/gppu.git") == "akarelin/gppu"

        bare = tmp_path / "remote.git"
        work = tmp_path / "repo"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)
        (work / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)

        clean = read_git_status(work)
        assert clean is not None
        assert clean["status_live"] is True
        assert clean["branch"] == "main"
        assert clean["upstream"] == "origin/main"
        assert clean["ahead"] == 0
        assert clean["behind"] == 0
        assert clean["dirty_files"] == 0
        assert clean["is_dirty"] is False
        assert clean["has_unpushed"] is False

        # One unpushed commit + staged + modified + untracked changes
        (work / "b.txt").write_text("two\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "b.txt"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "local"], check=True, capture_output=True)
        (work / "a.txt").write_text("modified\n", encoding="utf-8")
        (work / "c.txt").write_text("staged\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "c.txt"], check=True)
        (work / "u.txt").write_text("untracked\n", encoding="utf-8")

        dirty = read_git_status(work)
        assert dirty is not None
        assert dirty["ahead"] == 1
        assert dirty["behind"] == 0
        assert dirty["staged"] == 1
        assert dirty["modified"] == 1
        assert dirty["untracked"] == 1
        assert dirty["dirty_files"] == 3
        assert dirty["is_dirty"] is True
        assert dirty["has_unpushed"] is True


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

        # 10. VSCode extensions, third-party JS plugins, tools/archive Work/Projects must NOT false-positive
        vs_ext = identify_folder((".vscode-server", "bin", "abc123", "extensions", "media-preview"), ["package.json"])
        assert vs_ext.type == "folder"
        js_plugin = identify_folder(("Creekview", "graphs", "javascript", "plugins", "export"), ["package.json"])
        assert js_plugin.type == "folder"
        arc_work = identify_folder(("Archive", "_Alex", "Work"), [])
        assert arc_work.type == "folder"
        tool_proj = identify_folder(("SD.tools", "Tools", "OWLGrEd-1.6.11", "Projects"), [])
        assert tool_proj.type == "folder"
        year_proj = identify_folder(("OA", "2018", "Projects"), [])
        assert year_proj.type == "folder"
        obs_proj = identify_folder(("Projects",), [], location_kind="obsidian_vault")
        assert obs_proj.type == "folder"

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


class TestSessionIdentification:
    def test_identify_session_path_source_agnostic_rules(self):
        # 1. Antigravity transcript (both desktop and cli)
        agy_uid = "011eccda-1994-4887-91e1-ad737069f01e"
        agy = identify_session_path(
            (".gemini", "antigravity", "brain", agy_uid, ".system_generated", "logs", "transcript.jsonl")
        )
        assert agy is not None
        assert (agy.file_type, agy.harness, agy.identification_mode) == ("session", "agy", "path_only")
        assert agy.primary is not None and agy.primary.uid == agy_uid

        # Chunks inside Antigravity must be skipped
        assert (
            identify_session_path(
                (".gemini", "antigravity-cli", "brain", agy_uid, ".system_generated", "logs", "chunks", "transcript.jsonl")
            )
            is None
        )

        # 2. Codex rollout
        cx_uid = "01a057a0-ae07-7d12-acfc-2451c9eb96eb"
        cx = identify_session_path(("Work", "09", "01", f"rollout-2026-08-31T04-42-23-{cx_uid}.jsonl"))
        assert cx is not None and (cx.file_type, cx.harness, cx.primary.uid) == ("session", "cx", cx_uid)

        # 3. Claude Code subagent with parent UUID folder
        parent_uid = "c1dab221-fd0b-4ba9-85b6-7069e6eb1a98"
        sub = identify_session_path(("dotClaude", "projects", "D--Dev-RAN", parent_uid, "subagents", "agent-a07f9338.jsonl"))
        assert sub is not None and sub.harness == "cc"
        assert sub.primary is not None
        assert (sub.primary.uid, sub.primary.parent_uid, sub.primary.subagent) == ("a07f9338", parent_uid, True)
        assert sub.primary.cwd == "D--Dev-RAN"

        # 4. Prefixed cc-<uuid>.jsonl
        cc_uid = "c325d4a4-2666-4610-a20c-d12cc016fb30"
        pref = identify_session_path(("Projects", "10", "damaged-mirrors", f"cc-{cc_uid}.jsonl"))
        assert pref is not None and pref.harness == "cc" and pref.primary.uid == cc_uid

        # 5. Bare <uuid>.jsonl in session dir vs unrelated dir
        bare_ok = identify_session_path(("RAN", "AI", "hermes", "_session", f"{cc_uid}.jsonl"))
        assert bare_ok is not None and bare_ok.primary.uid == cc_uid
        assert identify_session_path(("Documents", "Random", f"{cc_uid}.jsonl")) is None

        # 6. Export file & ignored logs
        exp = identify_session_path(("OneDrive", "Exports", "conversations-000.json"))
        assert exp is not None and exp.file_type == "export"
        assert identify_session_path(("dotClaude", "journal.jsonl")) is None
        assert identify_session_path(("dotClaude", "history.jsonl")) is None

    def test_identify_local_session_file_and_scan_tree(self, tmp_path: Path):
        import json

        # Claude Code session
        cc_file = tmp_path / "Work" / "12" / "08" / "task" / "cc-demo.jsonl"
        cc_file.parent.mkdir(parents=True)
        cc_file.write_text(
            "\n".join(
                json.dumps(r)
                for r in (
                    {
                        "type": "user",
                        "sessionId": "11111111-1111-1111-1111-111111111111",
                        "uuid": "m1",
                        "cwd": "D:/Dev/RAN",
                        "timestamp": "2026-12-08T10:00:00Z",
                        "message": {"role": "user", "content": "Wire sessions into catalog"},
                    },
                    {
                        "type": "assistant",
                        "sessionId": "11111111-1111-1111-1111-111111111111",
                        "uuid": "m2",
                        "timestamp": "2026-12-08T10:02:00Z",
                        "message": {"role": "assistant", "model": "claude-opus-5", "content": [{"type": "text", "text": "Done"}]},
                    },
                )
            )
            + "\n",
            encoding="utf-8",
        )

        # Antigravity session with <USER_REQUEST>
        agy_uid = "22222222-2222-2222-2222-222222222222"
        agy_file = tmp_path / ".gemini" / "antigravity" / "brain" / agy_uid / ".system_generated" / "logs" / "transcript.jsonl"
        agy_file.parent.mkdir(parents=True)
        agy_file.write_text(
            "\n".join(
                json.dumps(r)
                for r in (
                    {
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "created_at": "2026-12-08T11:00:00Z",
                        "content": "<USER_REQUEST>\nBuild feature X\n</USER_REQUEST>\n<ADDITIONAL_METADATA>now</ADDITIONAL_METADATA>",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "created_at": "2026-12-08T11:01:00Z",
                        "model": "gemini-4",
                        "response": "Building X",
                    },
                )
            )
            + "\n",
            encoding="utf-8",
        )
        # Chunks copy should be skipped
        chunk_file = agy_file.parent / "chunks" / "transcript.jsonl"
        chunk_file.parent.mkdir(parents=True)
        chunk_file.write_text(agy_file.read_text(encoding="utf-8"), encoding="utf-8")

        # Anthropic web export (`conversations.json`)
        exp_file = tmp_path / "Exports" / "conversations.json"
        exp_file.parent.mkdir(parents=True)
        exp_file.write_text(
            json.dumps(
                [
                    {
                        "uuid": "33333333-3333-3333-3333-333333333333",
                        "name": "Web Claude Chat",
                        "created_at": "2026-12-07T09:00:00Z",
                        "updated_at": "2026-12-07T09:05:00Z",
                        "chat_messages": [
                            {"sender": "human", "created_at": "2026-12-07T09:00:00Z", "content": [{"type": "text", "text": "Hello"}]},
                            {"sender": "assistant", "created_at": "2026-12-07T09:01:00Z", "content": [{"type": "text", "text": "Hi"}]},
                        ],
                    }
                ]
            ),
            encoding="utf-8",
        )

        # Non-session JSONL should be ignored
        noise = tmp_path / "Work" / "LOG_mouse.jsonl"
        noise.write_text('{"event": "click", "x": 10}\n', encoding="utf-8")

        cc_ident = identify_local_session_file(cc_file)
        assert cc_ident is not None and (cc_ident.file_type, cc_ident.harness) == ("session", "cc")
        assert cc_ident.primary.uid == "11111111-1111-1111-1111-111111111111"
        assert cc_ident.primary.cwd == "D:/Dev/RAN"

        agy_ident = identify_local_session_file(agy_file)
        assert agy_ident is not None and (agy_ident.file_type, agy_ident.harness) == ("session", "agy")
        assert agy_ident.primary.uid == agy_uid
        assert agy_ident.primary.display_name == "Build feature X"

        exp_ident = identify_local_session_file(exp_file)
        assert exp_ident is not None and (exp_ident.file_type, exp_ident.harness) == ("export", "claude_ai")
        assert len(exp_ident.sessions) == 1 and exp_ident.sessions[0].title == "Web Claude Chat"

        assert identify_local_session_file(noise) is None

        scanned = scan_session_files(tmp_path, max_depth=8)
        found_harnesses = sorted(s.identity.harness for s in scanned)
        assert found_harnesses == ["agy", "cc", "claude_ai"]
