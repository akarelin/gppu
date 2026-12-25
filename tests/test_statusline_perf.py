"""Performance & import-hygiene regression tests for statusline and lazy gppu.app loading."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from statusline import agy, ld_task, stats, status_line

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
HEAVY_MODULES = ("gppu", "gppu.app", "gppu.gppu", "aiomqtt", "httpx", "jinja2", "yaml")


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "tester@example.invalid",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "tester@example.invalid",
        },
    )
    return r.stdout.strip()


def test_agy_dispatch_does_not_import_heavy_modules(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "task_state.json").write_text(
        json.dumps({
            "sessions": {
                "sess-fast": {
                    "last_checked_at": time.time(),
                    "active_work_id": "w1",
                    "tasks": [{
                        "id": "w1",
                        "title": "Fast statusline",
                        "path": "Platform > CLI > Fast statusline",
                        "work_state": "active",
                        "kind": "feature",
                        "link_status": "active",
                    }],
                }
            }
        }),
        encoding="utf-8",
    )
    cache_dir = tmp_path / "cache"
    code = (
        "import io, json, sys\n"
        f"sys.path.insert(0, {REPO_ROOT!r})\n"
        "sys.argv = ['statusline', '--agy']\n"
        f"sys.stdin = io.StringIO({json.dumps({'session_id': 'sess-fast', 'cwd': str(tmp_path), 'terminal_width': 140})!r})\n"
        "from statusline.__main__ import _dispatch\n"
        "_dispatch()\n"
        f"loaded = sorted(m for m in {HEAVY_MODULES!r} if m in sys.modules)\n"
        "print('LOADED:' + json.dumps(loaded))\n"
    )
    env = {
        **os.environ,
        "LD_API": "",
        "LD_TASK_STATE_DIR": str(state_dir),
        "STATUSLINE_CACHE_DIR": str(cache_dir),
        "OPENVIKING_HOME": str(tmp_path / "ov_empty"),
    }
    # Pre-seed empty ld_api_url cache so even cold lookup never imports gppu.
    env["LD_API"] = ""
    cache_dir.mkdir()
    from statusline.cache import SCHEMA, _cache_set
    old_env = os.environ.get("STATUSLINE_CACHE_DIR")
    os.environ["STATUSLINE_CACHE_DIR"] = str(cache_dir)
    try:
        _cache_set(f"{SCHEMA}:ld_api_url", "", ttl=300)
    finally:
        if old_env is None:
            os.environ.pop("STATUSLINE_CACHE_DIR", None)
        else:
            os.environ["STATUSLINE_CACHE_DIR"] = old_env

    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    assert "Platform › CLI · Fast statusline" in _plain(proc.stdout)
    loaded_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("LOADED:")][-1]
    assert json.loads(loaded_line.removeprefix("LOADED:")) == []


def test_codex_mcp_dispatch_does_not_import_heavy_modules(tmp_path):
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
    code = (
        "import io, json, sys\n"
        f"sys.path.insert(0, {REPO_ROOT!r})\n"
        "sys.argv = ['statusline', '--codex-mcp']\n"
        f"sys.stdin = type('_B', (), {{'buffer': io.BytesIO({req.encode('utf-8')!r})}})()\n"
        "from statusline.__main__ import _dispatch\n"
        "_dispatch()\n"
        f"loaded = sorted(m for m in {HEAVY_MODULES!r} if m in sys.modules)\n"
        "print('LOADED:' + json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ, "STATUSLINE_CACHE_DIR": str(tmp_path / "cache")},
        check=True,
    )
    lines = proc.stdout.splitlines()
    reply = json.loads(lines[0])
    assert reply["result"]["serverInfo"]["name"] == "ld-statusline"
    assert json.loads(lines[-1].removeprefix("LOADED:")) == []


def test_gppu_lazy_loads_app_without_eager_aiomqtt():
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {REPO_ROOT!r})\n"
        "import gppu\n"
        "before = {'app': 'gppu.app' in sys.modules, 'aiomqtt': 'aiomqtt' in sys.modules, 'in_dir': 'ServiceApp' in dir(gppu) and 'AsyncApp' in dir(gppu)}\n"
        "from gppu import AsyncApp, ServiceApp, AppService, mixin_Mqtt, mixin_Rest\n"
        "import gppu.app as ga\n"
        "after = {\n"
        "    'app': 'gppu.app' in sys.modules,\n"
        "    'match': (AsyncApp is ga.AsyncApp and ServiceApp is ga.ServiceApp and AppService is ga.AppService and mixin_Mqtt is ga.mixin_Mqtt and mixin_Rest is ga.mixin_Rest),\n"
        "}\n"
        "print(json.dumps({'before': before, 'after': after}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    res = json.loads(proc.stdout.strip().splitlines()[-1])
    assert res["before"] == {"app": False, "aiomqtt": False, "in_dir": True}
    assert res["after"] == {"app": True, "match": True}


def test_git_info_single_status_v2_and_worktree(tmp_path, monkeypatch):
    # Non-git directory spawns zero subprocesses.
    non_git = tmp_path / "plain"
    non_git.mkdir()
    calls: list[list[str]] = []
    real_run = subprocess.run

    def spy_run(args, *a, **kw):
        calls.append(list(args))
        return real_run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", spy_run)
    monkeypatch.delenv("GIT_DIR", raising=False)
    empty = stats.git_info(str(non_git))
    assert empty == {"branch": "", "dirty": False, "stash": 0, "ahead": 0, "behind": 0, "repo_name": "", "remotes": []}
    assert calls == []

    # Build a real git repo with remote, commit, stash, and dirty change.
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "remote", "add", "origin", "git@github.com:org/demo-repo.git")
    _git(repo, "remote", "add", "upstream", "https://github.com/vendor/demo-repo.git")
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "initial")

    # Create a stash entry.
    (repo / "a.txt").write_text("v2-stashed\n", encoding="utf-8")
    _git(repo, "stash", "push", "-m", "wip")

    # Create an unstaged modification.
    (repo / "a.txt").write_text("v3-dirty\n", encoding="utf-8")

    calls.clear()
    info = stats.git_info(str(repo))
    assert info["branch"] == "main"
    assert info["dirty"] is True
    assert info["stash"] == 1
    assert info["ahead"] == 0
    assert info["behind"] == 0
    assert info["repo_name"] == "demo-repo"
    assert info["remotes"] == [("origin", "org/demo-repo"), ("upstream", "vendor/demo-repo")]
    assert len(calls) == 1
    assert calls[0][:2] == ["git", "--no-optional-locks"]
    assert calls[0][-4:] == ["status", "--porcelain=v2", "--branch", "-uno"]

    # Linked worktree resolves .git file pointer + commondir.
    wt = tmp_path / "demo-wt"
    _git(repo, "worktree", "add", "-b", "feat/fast", str(wt))
    calls.clear()
    wt_info = stats.git_info(str(wt))
    assert wt_info["branch"] == "feat/fast"
    assert wt_info["dirty"] is False
    assert wt_info["stash"] == 1
    assert wt_info["repo_name"] == "demo-wt"
    assert wt_info["remotes"] == [("origin", "org/demo-repo"), ("upstream", "vendor/demo-repo")]
    assert len(calls) == 1

    # Detached HEAD returns 7-char short OID.
    head_sha = _git(wt, "rev-parse", "HEAD")
    _git(wt, "checkout", "--detach", "HEAD")
    det_info = stats.git_info(str(wt))
    assert det_info["branch"] == head_sha[:7]


def test_agy_runs_git_ov_and_ld_concurrently(monkeypatch):
    barrier = threading.Barrier(3, timeout=2.0)

    def fake_git(_cwd):
        barrier.wait()
        return {"branch": "main", "dirty": False, "ahead": 0, "behind": 0, "stash": 0, "remotes": []}

    def fake_ov(_sid):
        barrier.wait()
        return {"health": "ok", "latency_ms": 15}

    def fake_ld(_sid, *, hydrate=False):
        barrier.wait()
        return {"epic": "Platform", "path_epic": "Platform", "title": "Parallel fetch", "kind": "feature", "kind_icon": "✨"}

    monkeypatch.setattr(agy, "_get_git", fake_git)
    monkeypatch.setattr(agy, "_get_ov", fake_ov)
    monkeypatch.setattr(agy, "ld_task_stats", fake_ld)
    monkeypatch.setattr(agy.socket, "gethostname", lambda: "dev-host")

    rendered = _plain(agy.format_agy_line({"session_id": "s-par", "cwd": "/work/repo", "terminal_width": 160}))
    assert "main" in rendered
    assert "⚡ 15ms" in rendered
    assert "✨ Platform · Parallel fetch" in rendered


def test_ld_api_url_caches_lazy_glob_for_300s(tmp_path, monkeypatch):
    monkeypatch.delenv("LD_API", raising=False)
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "cache"))
    calls = 0

    def fake_resolve():
        nonlocal calls
        calls += 1
        return "https://example.invalid/ld/v1"

    monkeypatch.setattr(ld_task, "glob", ld_task._lazy_glob)
    monkeypatch.setattr(ld_task, "_resolve_api_from_gppu", fake_resolve)

    assert ld_task._api_base() == "https://example.invalid/ld/v1"
    assert ld_task._api_base() == "https://example.invalid/ld/v1"
    assert calls == 1

    monkeypatch.setenv("LD_API", "https://override.invalid/ld/v1/")
    assert ld_task._api_base() == "https://override.invalid/ld/v1"
    assert calls == 1


def test_classic_claude_code_mode_renders(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path / "ld"))
    monkeypatch.setenv("OPENVIKING_HOME", str(tmp_path / "ov"))
    monkeypatch.delenv("LD_API", raising=False)
    monkeypatch.setattr(ld_task, "glob", lambda _k: None)
    monkeypatch.setattr(status_line, "StatusLine", lambda: None)
    monkeypatch.setattr(status_line.socket, "gethostname", lambda: "dev-host")

    payload = {
        "session_id": "cc-1",
        "model": {"display_name": "Opus 4.7"},
        "workspace": {"project_dir": str(tmp_path), "current_dir": str(tmp_path)},
        "context_window": {"context_window_size": 1_000_000, "used_percentage": 12},
    }
    monkeypatch.setattr(status_line.sys, "stdin", io.StringIO(json.dumps(payload)))
    status_line.main([])
    out = _plain(capsys.readouterr().out)
    assert "O 4.7·1M" in out
    assert "12%" in out
    assert "dev-host" in out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX self-extracting launcher")
def test_pack_posix_extracts_once_and_preserves_stdin(tmp_path):
    from statusline.pack_posix import pack_onedir

    src = tmp_path / "onedir"
    src.mkdir()
    script = src / "statusline"
    script.write_text("#!/bin/sh\necho \"ARGS:$*|STDIN:$(cat)\"\n", encoding="utf-8")
    script.chmod(0o755)
    (src / "marker.txt").write_text("ok", encoding="utf-8")

    out_bin = tmp_path / "statusline-packed"
    info = pack_onedir(src, out_bin)
    assert out_bin.is_file()

    xdg = tmp_path / "xdg"
    stale_dir = xdg / "statusline" / "bin" / "oldhash000000000"
    stale_dir.mkdir(parents=True)
    env = {**os.environ, "XDG_CACHE_HOME": str(xdg)}

    # Cold run: extracts archive, prunes old hash, and preserves piped stdin.
    cold = subprocess.run([str(out_bin), "--agy"], input='{"k":1}', text=True, capture_output=True, env=env, check=True)
    assert cold.stdout.strip() == 'ARGS:--agy|STDIN:{"k":1}'
    assert not stale_dir.exists()
    cached_bin = xdg / "statusline" / "bin" / str(info["hash"]) / "statusline"
    assert cached_bin.is_file()

    # Warm run: execs cached binary directly with stdin preserved.
    warm = subprocess.run([str(out_bin), "--agy"], input='{"k":2}', text=True, capture_output=True, env=env, check=True)
    assert warm.stdout.strip() == 'ARGS:--agy|STDIN:{"k":2}'

