"""Linked Data task status line widget: cache reads, epic/kind mapping, LINE2 rendering, and fail-open API fallback."""

import json
import re
import urllib.error

from statusline import ld_task
from statusline.status_line import _pre_render, _render_template
from statusline.templates import KIND_ICONS, LINE2, TEMPLATES


def _plain(value):
    return re.sub(r"\x1b\[[0-9;]*m", "", value)


def _write_state(tmp_path, sessions):
    (tmp_path / "task_state.json").write_text(
        json.dumps({"sessions": sessions}), encoding="utf-8"
    )


def test_reads_active_task_maps_kind_icon_and_counts_parallel_siblings(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    _write_state(tmp_path, {
        "s1": {
            "active_work_id": "t2",
            "active_work_ids": ["t2", "t3"],
            "tasks": [
                {
                    "id": "t1",
                    "title": "Done task",
                    "path": "Infrastructure > Done task",
                    "work_state": "completed",
                    "kind": "chore",
                },
                {
                    "id": "t2",
                    "title": "Fix graph",
                    "path": "Linked Data > Contacts > Fix graph",
                    "work_state": "active",
                    "kind": "problem",
                },
                {
                    "id": "t3",
                    "title": "Parallel feature",
                    "path": "Linked Data > Parallel feature",
                    "work_state": "active",
                    "kind": "feature",
                },
                {
                    "id": "t4",
                    "title": "Unhydrated closed task not in active_work_ids",
                    "path": "Linked Data > Old task",
                    "work_state": "active",
                    "kind": "feature",
                },
            ],
        },
    })

    info = ld_task.ld_task_stats("s1")
    assert info == {"epic": "Linked Data", "kind": "problem", "kind_icon": "🐛", "extra": 1}

    stats = {
        "project_name": "RAN",
        "project_folder": "~/Dev",
        "hostname": "alex-pc",
        "ld": info,
    }
    rendered = _pre_render(stats)
    assert _plain(rendered["ld_task"]) == "🐛 Linked Data +1"
    line2 = _plain(_render_template(LINE2, {**stats, **rendered}))
    assert "📂 ~/Dev | 🐛 Linked Data +1 | 💻 alex-pc" in line2


def test_every_canonical_kind_has_distinct_icon_and_unknown_falls_back(tmp_path, monkeypatch):
    assert len(KIND_ICONS) == 9
    assert len(set(KIND_ICONS.values())) == len(KIND_ICONS)

    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    _write_state(tmp_path, {
        "s_feat": {"tasks": [{"id": "t1", "path": "Linked Data > Build", "work_state": "active", "kind": "feature"}]},
        "s_unk": {"tasks": [{"id": "t2", "path": "Linked Data > Custom", "work_state": "active", "kind": "custom"}]},
    })

    feat = ld_task.ld_task_stats("s_feat")
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": feat})) == "✨ Linked Data"

    unk = ld_task.ld_task_stats("s_unk")
    assert unk == {"epic": "Linked Data", "kind": "custom", "kind_icon": "", "extra": 0}
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": unk})) == "🎯 Linked Data·custom"


def test_ignored_or_closed_only_session_renders_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    _write_state(tmp_path, {
        "ignored_sess": {"ignored": True, "tasks": [{"id": "t1", "path": "Linked Data > X", "work_state": "active", "kind": "feature"}]},
        "closed_sess": {"tasks": [{"id": "t2", "path": "Linked Data > Y", "work_state": "completed", "kind": "feature"}]},
    })

    assert ld_task.ld_task_stats("ignored_sess") == {}
    assert ld_task.ld_task_stats("closed_sess") == {}
    assert _plain(_render_template(TEMPLATES["ld_task"], {"ld": {}})) == ""


def test_api_fallback_hydrates_or_fails_open(tmp_path, monkeypatch):
    monkeypatch.setenv("LD_TASK_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(ld_task, "cached", lambda key, ttl, fn: fn())

    responses = {
        "/sessions?q=s-remote": {"items": [{"id": "2001-uuid", "uid": "s-remote"}]},
        "/pm/sessions/2001-uuid/files": {
            "work_items": [{"work_id": "0003-uuid", "link_status": "active"}],
        },
        "/pm/work/0003-uuid": {
            "work": {"path": "Game Studio > Tidebreak > Build scene", "work_state": "active", "kind": "feature"},
        },
    }

    def fake_get(url):
        for suffix, payload in responses.items():
            if suffix in url:
                return payload
        raise AssertionError(f"Unexpected URL {url}")

    monkeypatch.setattr(ld_task, "_api_get", fake_get)
    assert ld_task.ld_task_stats("s-remote") == {"epic": "Game Studio", "kind": "feature", "kind_icon": "✨", "extra": 0}

    def fail_get(url):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(ld_task, "_api_get", fail_get)
    assert ld_task.ld_task_stats("s-remote") == {}
