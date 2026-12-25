"""Weekly limit and effort status line metrics."""

import re

import statusline.status_line as status_line
from statusline.status_line import (
    _feffort_icon,
    _fremaining,
    _ftime_left,
    _pre_render,
    _render_template,
)
from statusline.templates import LINE1, TEMPLATES


def _plain(value):
    return re.sub(r"\x1b\[[0-9;]*m", "", value)


def test_time_left_switches_to_days_only_after_50_hours(monkeypatch):
    now = 2_000_000
    monkeypatch.setattr(status_line.time, "time", lambda: now)

    assert _ftime_left(now + 49 * 3600 + 3599) == "49h"
    assert _ftime_left(now + 50 * 3600) == "50h"
    assert _ftime_left(now + 50 * 3600 + 1) == "2d"
    assert _ftime_left(now + 7 * 86400 - 1) == "6d"


def test_weekly_limit_shows_percent_left_and_time_left(monkeypatch):
    now = 2_000_000
    monkeypatch.setattr(status_line.time, "time", lambda: now)
    ctx = {
        "rate_limits": {
            "seven_day": {
                "used_percentage": 90.4,
                "resets_at": now + 52 * 3600,
            },
        },
    }

    assert _plain(_render_template(TEMPLATES["limit_7d"], ctx)) == "📅 10% ↻2d"


def test_compact_host_agent_repo_tokens_and_theme_override(tmp_path, monkeypatch):
    from statusline.templates import (
        LINE2,
        LINE3,
        format_agent_badge,
        format_host,
        format_token_metric,
        shorten_git_remote,
    )

    assert format_agent_badge("architect") == "🏛️ architect"
    assert format_agent_badge("pm") == "📋 pm"
    assert format_agent_badge("ld-pm") == "📋 ld-pm"
    assert format_agent_badge("iot-pm") == "📋 iot-pm"
    assert format_agent_badge("infra-pm") == "📋 infra-pm"
    assert format_agent_badge("product") == "🧭 product"
    assert format_agent_badge("business-agent") == "💼 business-agent"
    assert format_agent_badge("business-ops") == "💼 business-ops"
    assert format_agent_badge("ld-dev") == "💻 ld-dev"
    assert format_agent_badge("ld-dev-worker1") == "💻 ld-dev-worker1"
    assert format_agent_badge("iot-dev") == "💻 iot-dev"
    assert format_agent_badge("infra-ops") == "🔧 infra-ops"
    assert format_agent_badge("infra-ops-net") == "🔧 infra-ops-net"
    assert format_agent_badge("triage-agent") == "🔧 triage-agent"
    assert format_agent_badge("ld-ux") == "🎨 ld-ux"
    assert format_agent_badge("ld-intake") == "📥 ld-intake"
    assert format_agent_badge("personal-assistant") == "🛎️ personal-assistant"
    assert format_agent_badge("chmo") == "🛎️ chmo"
    assert format_agent_badge("custom-helper") == "🤖 custom-helper"

    assert format_host("iot") == "iot"
    assert format_host("five.c.karel.in") == "five"
    assert format_host("trix") == "trix"
    assert format_host("alex-pc") == "alex-pc"
    assert format_host("alex-mac") == "alex-mac"
    assert format_host("dev-host") == "dev-host"

    # .. shorten_git_remote strips akarelin/ with NO ⑂ fork glyph, keeps other orgs intact
    assert shorten_git_remote("akarelin/RAN") == "RAN"
    assert shorten_git_remote("akarelin/CRAP") == "CRAP"
    assert shorten_git_remote("org/demo-repo") == "org/demo-repo"
    assert "⑂" not in shorten_git_remote("akarelin/RAN")

    # .. T1 muted teal tokens (73, 72, 66): normal for bare/k, bold for M, inverted for B
    assert format_token_metric(88200, "tok_in", "↓") == "\x1b[38;5;73m↓88.2k\x1b[0m"
    assert format_token_metric(2_400_000, "tok_out", "↑") == "\x1b[38;5;72;1m↑2.4M\x1b[0m"
    assert format_token_metric(1_500_000_000, "tok_cache", "r:") == "\x1b[48;5;66;38;5;16;1mr:1.5B\x1b[0m"

    # .. Claude Code Row 2 & Row 3 harmonization
    stats = {
        "cwd": "/home/alex/RAN",
        "project_name": "RAN",
        "project_folder": "~",
        "hostname": "five",
        "git": {"remotes": [("origin", "akarelin/RAN")], "repo_root": "/home/alex/RAN", "branch": "master",
                "dirty": True, "ahead": 0, "behind": 53, "stash": 0},
        "ld": {"agent_slug": "architect", "path_epic": "Agentic Platform", "project": "Status Bar",
               "title": "Narrow statusline drops task", "kind_icon": "🐛", "work_state": "active",
               "assignee": "ld-dev", "assignee_type": "agent", "total_sessions": 2},
        "quota": {"text": "⏳ 29h/5d!!", "formatted": "⏳ \x1b[38;5;220m29h\x1b[0m\x1b[38;5;244m/5d\x1b[0m\x1b[38;5;196;1m!!\x1b[0m"},
    }
    rendered = _pre_render(stats)
    line2 = _plain(_render_template(LINE2, {**stats, **rendered}))
    line3 = _plain(_render_template(LINE3, {**stats, **rendered}))
    assert line2 == "🏛️ architect ✴ five | 📂 ~ | RAN:master *↓53"
    assert line3 == "⏳ 29h/5d!! | 🐛 Agentic Platform › Status Bar · Narrow statusline drops task | → ld-dev | 💬 2s"

    # .. Optional ~/.config/statusline/theme.yaml override works with zero rebuild
    theme_file = tmp_path / "theme.yaml"
    theme_file.write_text("colors:\n  agent: '38;5;201;1'\nagent_icons:\n  architect: '🏰'\n", encoding="utf-8")
    monkeypatch.setenv("STATUSLINE_THEME_FILE", str(theme_file))
    assert format_agent_badge("architect") == "🏰 architect"
    rendered2 = _pre_render(stats)
    assert "\x1b[38;5;201;1m🏰 architect\x1b[0m" in _render_template(LINE2, {**stats, **rendered2})


def test_weekly_remaining_brightens_then_turns_red():
    quiet = _fremaining("📅 80% 3d", 80)
    middle = _fremaining("📅 50% 2d", 50)
    near = _fremaining("📅 21% 1d", 21)
    danger = _fremaining("📅 20% 1d", 20)

    assert "\x1b[38;5;240m" in quiet
    assert "\x1b[38;5;247m" in middle
    assert "\x1b[38;5;255m" in near
    assert "\x1b[48;5;196;38;5;15;1m" in danger
    assert _plain(quiet) == "📅 80% 3d"
    assert _plain(danger) == "📅 20% 1d"


def test_effort_icons_cover_every_supported_state():
    icons = {
        level: _feffort_icon(level)
        for level in ("disabled", "low", "medium", "high", "xhigh", "max", "ultra")
    }

    assert {level: _plain(icon) for level, icon in icons.items()} == {
        "disabled": "⊘",
        "low": "·",
        "medium": "○",
        "high": "◔",
        "xhigh": "●",
        "max": "●",
        "ultra": "●",
    }
    assert "\x1b[38;5;37m" in icons["xhigh"]
    assert "\x1b[38;5;201m" in icons["ultra"]
    assert "\x1b[" not in icons["max"]


def test_effort_icon_follows_context_size():
    stats = {
        "model": {"display_name": "Opus 4.7"},
        "output_style": {"name": "default"},
        "context_window": {
            "context_window_size": 1_000_000,
            "used_percentage": None,
        },
        "effort": {"level": "xhigh"},
    }
    rendered = _pre_render(stats)

    assert _plain(_render_template(LINE1, {**stats, **rendered})) == "O 4.7·1M●"


def test_disabled_thinking_takes_precedence_over_effort():
    stats = {
        "model": {"display_name": "Opus 4.7"},
        "output_style": {"name": "default"},
        "context_window": {
            "context_window_size": 1_000_000,
            "used_percentage": None,
        },
        "effort": {"level": "ultra"},
        "thinking": {"enabled": False},
    }
    rendered = _pre_render(stats)

    assert _plain(_render_template(LINE1, {**stats, **rendered})) == "O 4.7·1M⊘"
