"""Linked Data task status line widget: explicit current_work, else the top open verified linked task, agent identity,
TTL refresh, and LINE2."""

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


def _not_found(url):
    return urllib.error.HTTPError(url, 404, "Not Found", None, None)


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
    # .. t3 from active_work_ids, then t4, the other open verified linked task
    assert info == {"epic": "Project Alpha", "kind": "problem", "kind_icon": "🐛", "extra": 2}

    stats = {
        "project_name": "workspace",
        "project_folder": "~/src",
        "hostname": "dev-host",
        "ld": info,
    }
    rendered = _pre_render(stats)
    assert _plain(rendered["ld_task"]) == "🐛 Project Alpha +2"
    line2 = _plain(_render_template(LINE2, {**stats, **rendered}))
    assert "📂 ~/src | 🐛 Project Alpha +2 | 💻 dev-host" in line2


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


def test_explicit_current_work_is_shown_and_none_stays_none(tmp_path, monkeypatch):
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
        # Persistent agent between tasks -> its slug and how much is assigned, never a task guessed from the lists.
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
        # Explicit active_work_id pointing to an abandoned/closed task -> nothing, not another linked task.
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
        # Regular session with linked tasks but NO active_work_id / current_work -> nothing.
        "s-no-current": {
            "last_checked_at": now,
            "tasks": delegated_tasks,
        },
    })

    assert ld_task.ld_task_stats("s-agent-idle", hydrate=True) == {"agent_slug": "coordinator", "agent_state": "1 active"}
    assert ld_task.ld_task_stats("s-agent-idle", hydrate=False) == {"agent_slug": "coordinator", "agent_state": "1 active"}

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
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": explicit_compact})).startswith("🤖 planner-pm 🧹 Platform → worker-dev")
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": {"agent_slug": "coordinator"}})) == "🤖 coordinator | ○ idle"
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": {"agent_slug": "coordinator", "agent_state": "2 active"}})) == "🤖 coordinator | 2 active"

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
        if url.endswith("/pm/sessions/s-stale/files"):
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
    # Single direct call to /pm/sessions/{session_id}/files — zero /sessions?q=, zero known_sid, zero /pm/work/{wid}!
    assert calls == ["https://ld.example.test/ld/v1/pm/sessions/s-stale/files"]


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
        if url.endswith("/pm/sessions/s-closed-live/files"):
            raise _not_found(url)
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
        "/pm/sessions/s-remote/files": {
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
    # .. the other open verified linked item counts as a sibling
    assert ld_task.ld_task_stats("s-remote") == {"epic": "Studio", "kind": "feature", "kind_icon": "✨", "extra": 1}

    def fail_get(url, timeout=0.6):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(ld_task, "_api_get", fail_get)
    assert ld_task.ld_task_stats("s-remote") == {}


@pytest.mark.parametrize("agent, expected", [("", {}), ("coordinator", {"agent_slug": "coordinator", "agent_state": "○ idle (1 queued)"})])
@pytest.mark.parametrize("hydrate", [True, False])
def test_api_without_current_work_shows_no_linked_task(tmp_path, monkeypatch, agent, expected, hydrate):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())
    calls = []

    def fake_get(url, timeout=0.6):
        calls.append(url)
        if "/pm/work?" in url:
            return {"items": [{"id": "w1", "type": "task", "work_state": "planned"}, {"id": "w2", "type": "task", "work_state": "completed"},
                              {"id": "p1", "type": "project", "work_state": "active"}]}
        return {
            "agent_slug": agent,
            "current_work_id": None,
            "current_work": None,
            "work_items": [
                {"work_id": f"w-{state}", "work_path": f"Platform > {state}", "work_state": state, "link_status": "active",
                 "assignee": "coordinator"} for state in ("in_progress", "active", "blocked", "planned")
            ],
        }

    monkeypatch.setattr(ld_task, "_api_get", fake_get)
    assert ld_task.ld_task_stats("s-idle", hydrate=hydrate) == expected
    assert calls == ["https://ld.example.test/ld/v1/pm/sessions/s-idle/files",
                     *(["https://ld.example.test/ld/v1/pm/work?assignee=coordinator&status=active&limit=200"] if agent else [])]


def test_live_fetch_asks_session_id_and_falls_back_to_known_sid_only_on_404(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())
    files = {"current_work": {"id": "w1", "work_path": "Platform > Status > One", "work_state": "active", "work_kind": "feature"}}
    calls = []

    def answer(status):
        def fake_get(url, timeout=0.6):
            calls.append(url.rsplit("/ld/v1", 1)[1])
            if "/sessions?q=" in url:
                raise AssertionError(f"/sessions?q= is never asked: {url}")
            if url.endswith("/pm/sessions/uid-1/files"):
                if status == 200:
                    return files
                raise urllib.error.HTTPError(url, status, "err", None, None)
            if url.endswith("/pm/sessions/2001-known/files"):
                return files
            raise AssertionError(f"Unexpected URL {url}")
        return fake_get

    monkeypatch.setattr(ld_task, "_api_get", answer(200))
    ok, data = ld_task._fetch_from_api_result("uid-1", known_sid="2001-known")
    assert ok and data["epic"] == "Platform" and calls == ["/pm/sessions/uid-1/files"]

    calls.clear()
    monkeypatch.setattr(ld_task, "_api_get", answer(404))
    ok, data = ld_task._fetch_from_api_result("uid-1", known_sid="2001-known")
    assert ok and data["epic"] == "Platform" and calls == ["/pm/sessions/uid-1/files", "/pm/sessions/2001-known/files"]

    calls.clear()
    monkeypatch.setattr(ld_task, "_api_get", answer(500))
    assert ld_task._fetch_from_api_result("uid-1", known_sid="2001-known") == (False, {})
    assert calls == ["/pm/sessions/uid-1/files"]

    calls.clear()
    monkeypatch.setattr(ld_task, "_api_get", answer(404))
    assert ld_task._fetch_from_api_result("uid-1", agent_slug="dev-agent") == (True, {"agent_slug": "dev-agent"})
    assert calls == ["/pm/sessions/uid-1/files"]


def test_explicit_current_work_counts_its_siblings_and_a_closed_one_shows_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    now = time.time()
    linked = [
        {"id": "w-done", "path": "Platform > Done", "work_state": "completed", "kind": "chore", "link_status": "active"},
        {"id": "w-blocked", "path": "Platform > Blocked", "work_state": "blocked", "kind": "problem", "link_status": "active"},
        {"id": "w-next", "path": "Studio > Next", "work_state": "active", "kind": "feature", "link_status": "active",
         "link_updated": "2026-12-22T09:00:00Z"},
        {"id": "w-new-link", "path": "Archive > Proposed", "work_state": "in_progress", "kind": "feature", "link_status": "new"},
    ]
    _write_state(tmp_path, {
        "s-explicit": {
            "last_checked_at": now,
            "current_work": {"id": "w-blocked", "work_path": "Platform > Blocked", "work_state": "blocked", "work_kind": "problem"},
            "tasks": linked,
        },
        "s-closed": {
            "last_checked_at": now,
            "current_work": {"id": "w-done", "work_path": "Platform > Done", "work_state": "completed", "work_kind": "chore"},
            "tasks": linked,
        },
    })

    # .. explicit current_work wins over the better-ranked linked task; the other open verified one is its sibling
    assert ld_task.ld_task_stats("s-explicit") == {"epic": "Platform", "kind": "problem", "kind_icon": "🐛", "extra": 1}
    assert ld_task.ld_task_stats("s-closed") == {}


def test_persistent_agent_between_tasks_shows_neither_linked_tasks_nor_the_backlog(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    now = time.time()
    _write_state(tmp_path, {
        "s-agent": {
            "last_checked_at": now,
            "agent_slug": "coordinator",
            "current_work": None,
            "tasks": [
                {"id": "w-other", "path": "Platform > Other agent", "work_state": "in_progress", "kind": "problem",
                 "link_status": "active", "assignee": "worker-dev"},
                {"id": "w-own", "path": "Planning > Own linked", "work_state": "active", "kind": "plan",
                 "link_status": "active", "assignee": "Coordinator"},
            ],
            "assigned_tasks": [
                {"id": "w-backlog", "path": "Backlog > Own backlog", "work_state": "in_progress", "kind": "chore",
                 "link_status": "active", "assignee": "coordinator"},
            ],
        },
    })

    assert ld_task.ld_task_stats("s-agent", hydrate=True) == {"agent_slug": "coordinator", "agent_state": "1 active"}


def test_agent_slug_comes_from_local_agents_cache_when_task_state_lacks_it(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    (tmp_path / "agents_cache.json").write_text(json.dumps({"fetched_at": 0, "items": [
        {"slug": "retired-agent", "status": "retired", "active_session_uid": "s-agent"},
        {"slug": "off-agent", "enabled": False, "active_session_uid": "s-agent"},
        {"slug": "coordinator", "status": "active", "canonical_session_id": "2001-AGENT"},
    ]}), encoding="utf-8")
    _write_state(tmp_path, {
        "s-agent": {
            "last_checked_at": time.time(),
            "session_id": "2001-agent",
            "tasks": [
                {"id": "w-other", "path": "Platform > Other", "work_state": "active", "kind": "problem", "assignee": "worker-dev"},
                {"id": "w-own", "path": "Planning > Own", "work_state": "active", "kind": "plan", "assignee": "coordinator"},
            ],
        },
    })
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    monkeypatch.setattr(ld_task, "_api_get", lambda url, timeout=0.6: {"items": []} if "/pm/work?assignee=coordinator" in url
                        else pytest.fail(f"no network: {url}"))

    assert ld_task._cached_agent_slug("s-agent", "2001-agent") == "coordinator"
    assert ld_task._cached_agent_slug("s-agent") == ""
    assert ld_task.ld_task_stats("s-agent") == {"agent_slug": "coordinator", "agent_state": "○ idle"}
    (tmp_path / "agents_cache.json").unlink()
    assert ld_task._cached_agent_slug("s-agent", "2001-agent") == ""


def test_fresh_local_current_work_survives_an_empty_live_refresh_for_15_seconds(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())
    monkeypatch.setattr(ld_task, "_api_get", lambda url, timeout=0.6: {"current_work_id": None, "work_items": []})
    entry = {
        "session_id": "2001-sess",
        "last_checked_at": time.time() - 120.0,
        "active_work_id": "w-just",
        "current_work": {"id": "w-just", "work_path": "Platform > Just chosen", "work_state": "active", "work_kind": "feature"},
    }
    _write_state(tmp_path, {
        "s-fresh": {**entry, "current_work_updated_at": time.time() - 2.0},
        "s-old": {**entry, "current_work_updated_at": time.time() - 60.0},
    })

    assert ld_task.ld_task_stats("s-fresh") == {"epic": "Platform", "kind": "feature", "kind_icon": "✨", "extra": 0}
    assert ld_task.ld_task_stats("s-old") == {}


def test_agent_without_a_task_shows_its_queue_or_that_it_is_unknown(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("STATUSLINE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("LD_API", "https://ld.example.test/ld/v1")
    fresh = lambda *states: {"agent_slug": "coordinator", "assigned_tasks_checked_at": time.time(),
                             "assigned_tasks": [{"id": f"w{i}", "work_state": s} for i, s in enumerate(states)]}
    monkeypatch.setattr(ld_task, "_api_get", lambda url, timeout=0.6: pytest.fail(f"no network: {url}"))
    assert ld_task._agent_state("coordinator", fresh("active", "in_progress", "planned", "completed")) == "2 active"
    assert ld_task._agent_state("coordinator", fresh("planned", "planned", "blocked")) == "○ idle (2 queued)"
    assert ld_task._agent_state("coordinator", fresh()) == "○ idle"

    def offline(url, timeout=0.6):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(ld_task, "_api_get", offline)
    stale = {**fresh("active"), "assigned_tasks_checked_at": time.time() - 3600}
    assert ld_task._agent_state("coordinator", stale) == "○ no task bound"  # .. an unreachable d26 is not an idle agent
    assert "offline" in capsys.readouterr().err
