"""Linked Data task status line widget: priority ranking, TTL refresh, API config hygiene, and LINE2 rendering."""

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
            "tasks": [{"id": "t1", "path": "Project Alpha > Build", "work_state": "active", "kind": "feature"}],
        },
        "s_unk": {
            "last_checked_at": now,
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


def test_selection_ranks_verified_state_and_recency_over_alphabetical_planned_trap(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    now = time.time()
    tasks = [
        {
            "id": "w-trap",
            "title": "Alpha archive backlog",
            "path": "Domain A > Subdomain > Alpha archive backlog",
            "work_state": "planned",
            "kind": "feature",
            "link_status": "new",
            "link_updated": "2026-12-21T12:00:00+00:00",
            "work_updated": "2026-12-21T12:00:00+00:00",
        },
        {
            "id": "w-abandoned",
            "title": "Abandoned active target",
            "path": "Platform > Abandoned active target",
            "work_state": "abandoned",
            "kind": "problem",
            "link_status": "active",
        },
    ]
    for i in range(50):
        tasks.append({
            "id": f"w-done-{i}",
            "title": f"Backlog done {i:02d}",
            "path": f"Platform > Backlog done {i:02d}",
            "work_state": "completed",
            "kind": "chore",
            "link_status": "active",
        })
    tasks.extend([
        {
            "id": "w-verified-planned",
            "title": "Beta verified planned",
            "path": "Platform > Beta verified planned",
            "work_state": "planned",
            "kind": "plan",
            "link_status": "active",
            "link_updated": "2026-12-21T11:55:00+00:00",
        },
        {
            "id": "w-older-active",
            "title": "Gamma older active",
            "path": "Platform > Gamma older active",
            "work_state": "active",
            "kind": "feature",
            "link_status": "active",
            "link_updated": "2026-12-21T08:00:00+00:00",
        },
        {
            "id": "w-newer-active",
            "title": "Zeta newest active",
            "path": "Platform > Tooling > Zeta newest active",
            "work_state": "active",
            "kind": "problem",
            "link_status": "active",
            "link_updated": "2026-12-21T11:30:00+00:00",
        },
        {
            "id": "w-in-progress",
            "title": "Zebra in progress",
            "path": "Platform > Tooling > Zebra in progress",
            "work_state": "in_progress",
            "kind": "breakfix",
            "link_status": "active",
            "link_updated": "2026-12-21T09:00:00+00:00",
        },
    ])

    _write_state(tmp_path, {
        "s-multi": {
            "last_checked_at": now,
            "active_work_id": "w-abandoned",
            "active_work_ids": ["w-trap", "w-abandoned"],
            "tasks": tasks,
        },
    })

    # Abandoned active_work_id + stale proposed active_work_ids must NOT pin the alphabetical planned/new trap.
    selected = ld_task.ld_task_stats("s-multi", hydrate=True)
    assert selected["id"] == "w-in-progress"
    assert selected["title"] == "Zebra in progress"
    assert selected["kind"] == "breakfix"

    # Explicit active_work_id pointing to an unverified ('new') link is ignored in favor of verified active task.
    _write_state(tmp_path, {
        "s-unverified-pin": {
            "last_checked_at": now,
            "active_work_id": "w-trap",
            "tasks": [tasks[0], tasks[-3], tasks[-2]],
        },
    })
    picked = ld_task.ld_task_stats("s-unverified-pin", hydrate=True)
    assert picked["id"] == "w-newer-active"
    assert picked["title"] == "Zeta newest active"


def test_stale_cache_refreshes_from_inline_session_files_without_n_plus_1(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://example.invalid/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    _write_state(tmp_path, {
        "s-stale": {
            "session_id": "2001-sess-uuid",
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
                "work_items": [
                    {
                        "work_id": "w-trap",
                        "work_title": "Alpha proposed trap",
                        "work_path": "Archive > Alpha proposed trap",
                        "work_state": "planned",
                        "work_kind": "feature",
                        "link_status": "new",
                        "link_updated": "2026-12-21T12:00:00+00:00",
                    },
                    {
                        "work_id": "w-live",
                        "work_title": "Zeta live active task",
                        "work_path": "Platform > Status > Zeta live active task",
                        "work_state": "in_progress",
                        "work_kind": "problem",
                        "link_status": "active",
                        "link_updated": "2026-12-21T11:50:00+00:00",
                        "assignee": "Worker",
                        "assignee_type": "human",
                    },
                ],
            }
        raise AssertionError(f"Unexpected N+1 or lookup call: {url}")

    monkeypatch.setattr(ld_task, "_api_get", fake_get)
    info = ld_task.ld_task_stats("s-stale")
    assert info == {"epic": "Platform", "kind": "problem", "kind_icon": "🐛", "extra": 1}
    # Single direct call to /pm/sessions/{known_sid}/files — zero /sessions?q= and zero /pm/work/{wid}!
    assert calls == ["https://example.invalid/ld/v1/pm/sessions/2001-sess-uuid/files"]


def test_closed_or_reassigned_selected_task_triggers_live_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://example.invalid/ld/v1")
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
                    "assignee": "Agent",
                },
            ],
        },
    })

    def fake_get(url, timeout=0.6):
        if url.endswith("/pm/work/w-closed"):
            return {"work": {"id": "w-closed", "work_state": "completed", "display_name": "Just completed task"}}
        if url.endswith("/pm/sessions/2001-live-uuid/files"):
            return {
                "work_items": [
                    {
                        "work_id": "w-next",
                        "work_title": "Next active deliverable",
                        "work_path": "Platform > Status > Next active deliverable",
                        "work_state": "active",
                        "work_kind": "feature",
                        "link_status": "active",
                        "link_updated": "2026-12-21T12:15:00+00:00",
                    },
                ],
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


def test_api_fallback_hydrates_legacy_items_or_fails_open(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://example.invalid/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    responses = {
        "/sessions?q=s-remote": {"items": [{"id": "2001-uuid", "uid": "s-remote"}]},
        "/pm/sessions/2001-uuid/files": {
            "work_items": [
                {"work_id": f"0003-done-{i}", "link_status": "active"} for i in range(5)
            ] + [
                {"work_id": "0003-active", "link_status": "active"},
            ],
        },
        "/pm/work/0003-active": {
            "work": {"path": "Studio > Project One > Build scene", "work_state": "active", "kind": "feature"},
        },
    }
    for i in range(5):
        responses[f"/pm/work/0003-done-{i}"] = {
            "work": {"path": f"Archive > Done {i}", "work_state": "completed", "kind": "chore"},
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


def test_unhydrated_legacy_items_never_fabricate_active_siblings(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("LD_API", "https://example.invalid/ld/v1")
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    def fake_get(url, timeout=0.6):
        if "/sessions?q=" in url:
            return {"items": [{"id": "2001-legacy", "uid": "s-legacy"}]}
        if url.endswith("/pm/sessions/2001-legacy/files"):
            return {
                "work_items": [
                    {"work_id": "w-good", "work_title": "Good task", "link_status": "active"},
                    {"work_id": "w-timeout", "work_title": "Timed out task", "link_status": "active"},
                ]
            }
        if url.endswith("/pm/work/w-good"):
            return {"work": {"path": "Platform > Good task", "work_state": "active", "kind": "feature"}}
        raise TimeoutError("timed out")

    monkeypatch.setattr(ld_task, "_api_get", fake_get)
    res = ld_task.ld_task_stats("s-legacy", hydrate=True)
    assert res["id"] == "w-good"
    assert res["extra"] == 0
    assert res["siblings"] == []
