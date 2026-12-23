"""Linked Data task status line widget: explicit current_work rendering, agent identity, TTL refresh, and LINE2."""

import json
import re
import time
import urllib.error

import pytest

from statusline import ld_task
from statusline.status_line import _pre_render, _render_template
from statusline.templates import KIND_ICONS, LINE2, TEMPLATES


def _plain(value):
    return re.sub(r"\x1b\[[0-9;]*m", "", value)


def _write_state(tmp_path, sessions):
    (tmp_path / "task_state.json").write_text(
        json.dumps({"sessions": sessions}), encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def _isolate_ld_env(tmp_path, monkeypatch):
    monkeypatch.delenv("LD_API", raising=False)
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "_sl_cache"))
    monkeypatch.setattr(ld_task, "glob", lambda _key: None)


def test_reads_active_task_maps_kind_icon_and_counts_parallel_siblings(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    _write_state(tmp_path, {
        "s1": {
            "last_checked_at": time.time(),
            "active_work_id": "t2",
            "active_work_ids": ["t2", "t3"],
            "tasks": [
                {
                    "id": "t1",
                    "title": "Done task",
                    "path": "Platform > Done task",
                    "work_state": "completed",
                    "kind": "chore",
                    "link_status": "active",
                },
                {
                    "id": "t2",
                    "title": "Fix graph",
                    "path": "Project Alpha > Module B > Fix graph",
                    "work_state": "active",
                    "kind": "problem",
                    "link_status": "active",
                },
                {
                    "id": "t3",
                    "title": "Parallel feature",
                    "path": "Project Alpha > Parallel feature",
                    "work_state": "active",
                    "kind": "feature",
                    "link_status": "active",
                },
                {
                    "id": "t4",
                    "title": "Old task outside active_work_ids",
                    "path": "Project Alpha > Old task",
                    "work_state": "active",
                    "kind": "feature",
                    "link_status": "active",
                },
            ],
        },
    })

    info = ld_task.ld_task_stats("s1")
    assert info == {"epic": "Project Alpha", "kind": "problem", "kind_icon": "🐛", "extra": 1}

    stats = {
        "project_name": "workspace",
        "project_folder": "~/src",
        "hostname": "dev-host",
        "ld": info,
    }
    rendered = _pre_render(stats)
    assert _plain(rendered["ld_task"]) == "🐛 Project Alpha +1"
    line2 = _plain(_render_template(LINE2, {**stats, **rendered}))
    assert "📂 ~/src | 🐛 Project Alpha +1 | 💻 dev-host" in line2


def test_every_canonical_kind_has_distinct_icon_and_unknown_falls_back(tmp_path, monkeypatch):
    assert len(KIND_ICONS) == 9
    assert len(set(KIND_ICONS.values())) == len(KIND_ICONS)

    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    now = time.time()
    _write_state(tmp_path, {
        "s_feat": {
            "last_checked_at": now,
            "active_work_id": "t1",
            "tasks": [{"id": "t1", "path": "Project Alpha > Build", "work_state": "active", "kind": "feature"}],
        },
        "s_unk": {
            "last_checked_at": now,
            "active_work_id": "t2",
            "tasks": [{"id": "t2", "path": "Project Alpha > Custom", "work_state": "active", "kind": "custom"}],
        },
    })

    feat = ld_task.ld_task_stats("s_feat")
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": feat})) == "✨ Project Alpha"

    unk = ld_task.ld_task_stats("s_unk")
    assert unk == {"epic": "Project Alpha", "kind": "custom", "kind_icon": "", "extra": 0}
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": unk})) == "🎯 Project Alpha·custom"


def test_ignored_or_closed_only_session_renders_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    now = time.time()
    _write_state(tmp_path, {
        "ignored_sess": {
            "last_checked_at": now,
            "ignored": True,
            "tasks": [{"id": "t1", "path": "Project Alpha > X", "work_state": "active", "kind": "feature"}],
        },
        "closed_sess": {
            "last_checked_at": now,
            "tasks": [{"id": "t2", "path": "Project Alpha > Y", "work_state": "completed", "kind": "feature"}],
        },
    })

    assert ld_task.ld_task_stats("ignored_sess") == {}
    assert ld_task.ld_task_stats("ignored_sess", hydrate=True) == {"ignored": True}
    assert ld_task.ld_task_stats("closed_sess") == {}
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": {}})) == ""


def test_unconfigured_api_returns_empty_without_network_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    def fail_if_called(url, timeout=0.6):
        raise AssertionError(f"Should not call network when unconfigured: {url}")

    monkeypatch.setattr(ld_task, "_api_get", fail_if_called)
    assert ld_task._api_base() == ""
    assert ld_task.ld_task_stats("s-unconfigured") == {}
    assert ld_task._fetch_work_detail("w-1") == {}


def test_dumb_renderer_uses_explicit_current_work_only_and_never_guesses(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    now = time.time()
    delegated_tasks = [
        {
            "id": "w-delegated",
            "title": "Delegated worker task",
            "path": "Platform > Core > Delegated worker task",
            "work_state": "in_progress",
            "kind": "problem",
            "assignee": "worker-dev",
            "assignee_type": "agent",
            "link_status": "active",
        },
    ]
    assigned_tasks = [
        {
            "id": "w-own-1",
            "title": "Coordinator roadmap task",
            "path": "Platform > Planning > Coordinator roadmap task",
            "work_state": "in_progress",
            "kind": "plan",
            "assignee": "coordinator",
            "assignee_type": "agent",
            "link_status": "active",
        },
    ]

    _write_state(tmp_path, {
        # Persistent agent between tasks: NO current_work / active_work_id -> returns ONLY agent_slug (never guesses!).
        "s-agent-idle": {
            "last_checked_at": now,
            "agent_slug": "coordinator",
            "active_work_id": None,
            "current_work": None,
            "tasks": delegated_tasks,
            "assigned_tasks": assigned_tasks,
        },
        # Persistent agent with explicit current_work -> renders that exact task + agent_slug.
        "s-agent-explicit": {
            "last_checked_at": now,
            "agent_slug": "planner-pm",
            "active_work_id": "w-explicit",
            "current_work": {
                "id": "w-explicit",
                "title": "Review release checklist",
                "work_path": "Platform > Releases > Review release checklist",
                "work_state": "active",
                "work_kind": "chore",
                "assignee": "worker-dev",
                "assignee_type": "agent",
            },
            "tasks": delegated_tasks,
        },
        # Explicit active_work_id pointing to an abandoned/closed task -> renders empty (never jumps to another task).
        "s-closed-pin": {
            "last_checked_at": now,
            "active_work_id": "w-abandoned",
            "tasks": [
                {
                    "id": "w-abandoned",
                    "title": "Abandoned target",
                    "path": "Platform > Abandoned target",
                    "work_state": "abandoned",
                    "kind": "problem",
                    "link_status": "active",
                },
                *delegated_tasks,
            ],
        },
        # Regular session with linked tasks but NO active_work_id / current_work -> renders empty (zero heuristics).
        "s-no-current": {
            "last_checked_at": now,
            "tasks": delegated_tasks,
        },
    })

    assert ld_task.ld_task_stats("s-agent-idle", hydrate=True) == {"agent_slug": "coordinator"}
    assert ld_task.ld_task_stats("s-agent-idle", hydrate=False) == {"agent_slug": "coordinator"}

    explicit = ld_task.ld_task_stats("s-agent-explicit", hydrate=True)
    assert explicit["agent_slug"] == "planner-pm"
    assert explicit["id"] == "w-explicit"
    assert explicit["title"] == "Review release checklist"
    assert explicit["assignee"] == "worker-dev"
    assert explicit["kind"] == "chore"

    explicit_compact = ld_task.ld_task_stats("s-agent-explicit", hydrate=False)
    assert explicit_compact["agent_slug"] == "planner-pm"
    assert explicit_compact["epic"] == "Platform"
    assert explicit_compact["assignee"] == "worker-dev"

    assert ld_task.ld_task_stats("s-closed-pin", hydrate=True) == {}
    assert ld_task.ld_task_stats("s-no-current", hydrate=True) == {}


def test_stale_cache_refreshes_explicit_current_work_without_n_plus_1(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    _write_state(tmp_path, {
        "s-stale": {
            "session_id": "2001-sess-uuid",
            "agent_slug": "planner-pm",
            "last_checked_at": time.time() - 120.0,
            "active_work_id": "w-old",
            "tasks": [
                {
                    "id": "w-old",
                    "title": "Stale cached task",
                    "path": "Legacy > Stale cached task",
                    "work_state": "planned",
                    "kind": "feature",
                    "link_status": "active",
                },
            ],
        },
    })

    calls = []

    def fake_get(url, timeout=0.6):
        calls.append(url)
        if url.endswith("/pm/sessions/2001-sess-uuid/files"):
            return {
                "current_work_id": "w-live",
                "current_work": {
                    "id": "w-live",
                    "title": "Zeta live active task",
                    "work_path": "Platform > Status > Zeta live active task",
                    "work_state": "in_progress",
                    "work_kind": "problem",
                    "assignee": "worker-dev",
                    "assignee_type": "agent",
                },
                "work_items": [
                    {
                        "work_id": "w-trap",
                        "work_title": "Alpha proposed trap",
                        "work_path": "Archive > Alpha proposed trap",
                        "work_state": "planned",
                        "work_kind": "feature",
                        "link_status": "new",
                    },
                ],
            }
        raise AssertionError(f"Unexpected N+1 or lookup call: {url}")

    monkeypatch.setattr(ld_task, "_api_get", fake_get)
    info = ld_task.ld_task_stats("s-stale")
    assert info == {
        "epic": "Platform",
        "kind": "problem",
        "kind_icon": "🐛",
        "extra": 0,
        "agent_slug": "planner-pm",
        "assignee": "worker-dev",
        "assignee_type": "agent",
    }
    # Single direct call to /pm/sessions/{known_sid}/files — zero /sessions?q= and zero /pm/work/{wid}!
    assert calls == ["https://ld.example.test/ld/v1/pm/sessions/2001-sess-uuid/files"]


def test_closed_selected_task_refreshes_explicit_current_work_or_clears(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    _write_state(tmp_path, {
        "s-closed-live": {
            "session_id": "2001-live-uuid",
            "last_checked_at": time.time(),
            "active_work_id": "w-closed",
            "tasks": [
                {
                    "id": "w-closed",
                    "title": "Just completed task",
                    "path": "Platform > Just completed task",
                    "work_state": "active",
                    "kind": "feature",
                    "link_status": "active",
                    "assignee": "worker-dev",
                },
            ],
        },
    })

    def fake_get(url, timeout=0.6):
        if url.endswith("/pm/work/w-closed"):
            return {"work": {"id": "w-closed", "work_state": "completed", "display_name": "Just completed task"}}
        if url.endswith("/pm/sessions/2001-live-uuid/files"):
            return {
                "current_work_id": "w-next",
                "current_work": {
                    "id": "w-next",
                    "title": "Next active deliverable",
                    "work_path": "Platform > Status > Next active deliverable",
                    "work_state": "active",
                    "work_kind": "feature",
                },
                "work_items": [],
            }
        if url.endswith("/pm/work/w-next"):
            return {
                "work": {
                    "id": "w-next",
                    "display_name": "Next active deliverable",
                    "path": "Platform > Status > Next active deliverable",
                    "work_state": "active",
                    "kind": "feature",
                    "total_files": 3,
                    "changed_files": 1,
                },
            }
        raise AssertionError(f"Unexpected URL {url}")

    monkeypatch.setattr(ld_task, "_api_get", fake_get)
    info = ld_task.ld_task_stats("s-closed-live", hydrate=True)
    assert info["id"] == "w-next"
    assert info["title"] == "Next active deliverable"
    assert info["changed_files"] == 1
    assert info["total_files"] == 3


def test_api_cold_cache_reads_explicit_current_work_or_fails_open(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    responses = {
        "/sessions?q=s-remote": {"items": [{"id": "2001-uuid", "uid": "s-remote"}]},
        "/pm/sessions/2001-uuid/files": {
            "current_work_id": "0003-active",
            "work_items": [
                {"work_id": "0003-other", "work_title": "Other linked item", "work_state": "active", "link_status": "active"},
                {"work_id": "0003-active", "link_status": "active"},
            ],
        },
        "/pm/work/0003-active": {
            "work": {"path": "Studio > Project One > Build scene", "work_state": "active", "kind": "feature"},
        },
    }

    def fake_get(url, timeout=0.6):
        for suffix, payload in responses.items():
            if suffix in url:
                return payload
        raise AssertionError(f"Unexpected URL {url}")

    monkeypatch.setattr(ld_task, "_api_get", fake_get)
    assert ld_task.ld_task_stats("s-remote") == {"epic": "Studio", "kind": "feature", "kind_icon": "✨", "extra": 0}

    def fail_get(url, timeout=0.6):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(ld_task, "_api_get", fail_get)
    assert ld_task.ld_task_stats("s-remote") == {}


def test_api_without_current_work_never_fabricates_from_work_items(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    def fake_get(url, timeout=0.6):
        if "/sessions?q=" in url:
            return {"items": [{"id": "2001-legacy", "uid": "s-legacy"}]}
        if url.endswith("/pm/sessions/2001-legacy/files"):
            return {
                "current_work_id": None,
                "current_work": None,
                "work_items": [
                    {"work_id": "w-good", "work_title": "Old linked task", "work_path": "Platform > Old linked task", "work_state": "active", "link_status": "active"},
                ],
            }
        raise AssertionError(f"Should not fetch work detail when current_work is unset: {url}")

    monkeypatch.setattr(ld_task, "_api_get", fake_get)
    assert ld_task.ld_task_stats("s-legacy", hydrate=True) == {}
