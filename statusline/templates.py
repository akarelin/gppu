"""Status line templates: one built-in set, optional `~/.config/statusline/theme.yaml` override.

Jinja templates with pre-rendered widget values.
Filters: c(color,prefix,suffix) ansi(code) sep(char,color) tok ms ago pct host_label repo_label agent_badge
Colors: TColor names (DC DY BG DR DM DB DIM GRAY2 …)
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from typing import Any

CONTEXT_BAR_WIDTH = 60
GIT_TTL = 10
JSONL_TTL = 2
LD_TTL = 15
OV_TTL = 5

LIMIT_GRADIENT: tuple[int, ...] = (196, 202, 208, 214, 220, 226, 190, 154, 118, 82, 46)
TOKEN_COLORS: tuple[int, int, int] = (73, 72, 66)  # T1 muted teal: in, out, cache-read

AGENT_ROLE_ICONS: dict[str, str] = {
    "architect": "🏛️",
    "pm": "📋",
    "ld-pm": "📋",
    "iot-pm": "📋",
    "infra-pm": "📋",
    "product": "🧭",
    "business-agent": "💼",
    "ld-dev": "💻",
    "iot-dev": "💻",
    "infra-ops": "🔧",
    "triage-agent": "🔧",
    "ld-ux": "🎨",
    "ld-intake": "📥",
    "personal-assistant": "🛎️",
    "chmo": "🛎️",
}
_AGENT_DEV_RE = re.compile(r"^(?:dev|[a-z0-9]+-dev(?:$|-.+))")
_AGENT_PM_RE = re.compile(r"^(?:pm|[a-z0-9]+-pm)$")
_AGENT_OPS_RE = re.compile(r"^(?:infra-.+|[a-z0-9]+-ops(?:$|-.+)|triage-agent)$")
_AGENT_UX_RE = re.compile(r"^(?:ux|[a-z0-9]+-ux)$")

PROVIDER_GLYPHS: dict[str, tuple[str, str]] = {
    "google": ("✦", "38;5;75"),
    "anthropic": ("✴", "38;5;215"),
    "openai": ("◎", "38;5;252"),
}

_AKARELIN_PREFIX_RE = re.compile(r"(^|[\s:])akarelin/", re.IGNORECASE)

DEFAULT_THEME: dict[str, Any] = {
    "colors": {
        "sep": "38;5;240",
        "agent": "38;5;87;1",
        "host": "38;5;135",
        "folder_repo": "38;5;244",
        "folder_plain": "38;5;255",
        "repo": "38;5;75",
        "repo_colon": "38;5;244",
        "branch": "38;5;220",
        "git_dirty": "38;5;196",
        "git_ahead": "38;5;82",
        "git_behind": "38;5;196",
        "git_stash": "38;5;135",
        "tok_in": "73",
        "tok_out": "72",
        "tok_cache": "66",
        "act_subagents": "38;5;141",
        "act_tasks": "38;5;110",
        "act_artifacts": "38;5;111",
        "act_cost": "38;5;244",
        "no_task": "38;5;244",
        "waiting_on": "38;5;220",
        "ov_bolt_fast": "38;5;82;1",
        "ov_bolt_mid": "38;5;220;1",
        "ov_bolt_warm": "38;5;220",
        "ov_bolt_slow": "38;5;196;1",
        "limit_safe": "38;5;108",
        "limit_safe_low": "38;5;214",
        "limit_reset": "38;5;244",
        "limit_bang1": "38;5;214",
        "limit_bang2": "38;5;196;1",
        "limit_danger_bg": "48;5;196;38;5;15;1",
        "limit_warn_bg": "48;5;208;38;5;16;1",
        "provider_google": "38;5;75",
        "provider_anthropic": "38;5;215",
        "provider_openai": "38;5;252",
    },
    "agent_icons": {},
    "provider_glyphs": {},
    "thresholds": {
        "shortfall_warn_hrs": 12.0,
        "shortfall_crit_hrs": 48.0,
        "pace_warn": 1.25,
        "pace_crit": 2.5,
        "burn_warn": 0.85,
        "burn_crit": 1.70,
        "danger_runway_hrs": 6.0,
        "warn_runway_hrs": 12.0,
        "bold_runway_hrs": 24.0,
        "gradient_max_hrs": 72.0,
        "safe_low_pct": 20.0,
    },
}

_THEME_CACHE: tuple[str, float, dict[str, Any]] | None = None


def theme_path() -> Path:
    override = os.environ.get("STATUSLINE_THEME_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "statusline" / "theme.yaml"


def load_theme() -> dict[str, Any]:
    """Load optional `~/.config/statusline/theme.yaml` merged over `DEFAULT_THEME` (cached by path + mtime)."""
    global _THEME_CACHE
    path = theme_path()
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        _THEME_CACHE = None
        return DEFAULT_THEME

    if _THEME_CACHE is not None and _THEME_CACHE[0] == key and _THEME_CACHE[1] == mtime:
        return _THEME_CACHE[2]

    merged: dict[str, Any] = {
        "colors": dict(DEFAULT_THEME["colors"]),
        "agent_icons": dict(DEFAULT_THEME["agent_icons"]),
        "provider_glyphs": dict(DEFAULT_THEME["provider_glyphs"]),
        "thresholds": dict(DEFAULT_THEME["thresholds"]),
    }
    try:
        import yaml

        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for section in ("colors", "agent_icons", "provider_glyphs", "thresholds"):
                if isinstance(loaded.get(section), dict):
                    merged[section].update(loaded[section])
    except Exception as exc:
        print(f"statusline: unreadable theme {path}: {exc}", file=sys.stderr)
        return DEFAULT_THEME

    _THEME_CACHE = (key, mtime, merged)
    return merged


def theme_color(key: str) -> str:
    return str(load_theme()["colors"].get(key, DEFAULT_THEME["colors"][key]))


def theme_threshold(key: str) -> float:
    return float(load_theme()["thresholds"].get(key, DEFAULT_THEME["thresholds"][key]))


def format_agent_badge(slug: str, kind: str = "") -> str:
    """Role icon + full agent slug text (`🏛️ architect`, `📋 ld-pm`, `💻 ld-dev`, `🔧 infra-ops`, fallback `🤖 <slug>`)."""
    raw = str(slug or "").strip()
    if not raw:
        return ""
    key = raw.lower()
    overrides = load_theme().get("agent_icons") or {}
    icon = overrides.get(key) or AGENT_ROLE_ICONS.get(key)
    if icon is None:
        if _AGENT_PM_RE.match(key):
            icon = "📋"
        elif key.startswith("business"):
            icon = "💼"
        elif _AGENT_DEV_RE.match(key):
            icon = "💻"
        elif _AGENT_OPS_RE.match(key):
            icon = "🔧"
        elif _AGENT_UX_RE.match(key):
            icon = "🎨"
        elif "intake" in key:
            icon = "📥"
        elif kind:
            k = str(kind).strip().lower()
            icon = overrides.get(k) or AGENT_ROLE_ICONS.get(k)
    return f"{icon or '🤖'} {raw}"


def format_host(hostname: str) -> str:
    """Plain short hostname text only (`five`, `trix`, `iot`, `seven`, `alex-pc`, `alex-mac` — zero icon/glyph)."""
    raw = str(hostname or "").strip()
    if not raw:
        return ""
    return raw.split(".", 1)[0]


def shorten_git_remote(remote: str) -> str:
    """Strip `akarelin/` owner prefix to bare repo (`RAN`, `CRAP`), keeping other `owner/repo` intact (NO `⑂`)."""
    raw = str(remote or "").strip()
    if not raw:
        return ""
    return _AKARELIN_PREFIX_RE.sub(r"\1", raw)


format_repo = shorten_git_remote


def home_rel(raw_dir: str) -> str:
    if not raw_dir:
        return ""
    home = str(Path.home()).replace("\\", "/")
    norm = raw_dir.replace("\\", "/")
    if norm.lower().startswith(home.lower()):
        return "~" + norm[len(home):]
    return norm


def _primary_remote(gi: dict[str, Any]) -> str:
    remotes = gi.get("remotes")
    if isinstance(remotes, list) and remotes:
        for name, url in remotes:
            if str(name).lower() == "origin" and url:
                return str(url).strip()
        return str(remotes[0][1]).strip()
    return str(gi.get("remote") or gi.get("repo_name") or "").strip()


def _is_at_repo_root(cwd: str, gi: dict[str, Any], repo_short: str) -> bool:
    if not cwd:
        return False
    repo_root = str(gi.get("repo_root") or "").strip()
    if repo_root:
        try:
            return Path(cwd).resolve() == Path(repo_root).resolve()
        except OSError:
            return Path(cwd) == Path(repo_root)
    return bool(repo_short and Path(cwd).name.lower() == repo_short.lower())


def format_folder_and_repo(cwd: str, gi: dict[str, Any]) -> tuple[str, str]:
    """Shared Slot 3 (folder) & Slot 4 (repo) renderer across AGY and Claude Code.

    - Inside git repo root: folder = `📂 <parent>` (`38;5;244`), repo = `RAN:master *↓53` (`38;5;75` / `:244` / `220`)
    - Inside git subfolder: folder = `📂 <cwd>` (`38;5;244`), repo = `CRAP:master *≡1`
    - Outside any git repo: folder = `📂 <cwd>` (`38;5;255` white), repo = `` (skipped cleanly)
    """
    is_git = bool(gi and (gi.get("branch") or gi.get("remotes") or gi.get("remote") or gi.get("repo_name")))
    if not is_git:
        folder_c = theme_color("folder_plain")
        folder_seg = f"\x1b[{folder_c}m📂 {home_rel(cwd)}\x1b[0m" if cwd else ""
        return folder_seg, ""

    raw_remote = _primary_remote(gi)
    if not raw_remote and cwd:
        raw_remote = Path(cwd).name
    repo_short = raw_remote.rsplit("/", 1)[-1] if raw_remote else ""
    repo_label = shorten_git_remote(raw_remote) if raw_remote else ""
    branch = str(gi.get("branch") or "").strip()

    markers: list[str] = []
    if gi.get("dirty"):
        markers.append(f"\x1b[{theme_color('git_dirty')}m*\x1b[0m")
    if gi.get("ahead"):
        markers.append(f"\x1b[{theme_color('git_ahead')}m↑{gi['ahead']}\x1b[0m")
    if gi.get("behind"):
        markers.append(f"\x1b[{theme_color('git_behind')}m↓{gi['behind']}\x1b[0m")
    if gi.get("stash"):
        markers.append(f"\x1b[{theme_color('git_stash')}m≡{gi['stash']}\x1b[0m")

    repo_part = f"\x1b[{theme_color('repo')}m{repo_label}\x1b[0m" if repo_label else ""
    if branch:
        if repo_part:
            repo_part += f"\x1b[{theme_color('repo_colon')}m:\x1b[0m\x1b[{theme_color('branch')}m{branch}\x1b[0m"
        else:
            repo_part = f"\x1b[{theme_color('branch')}m{branch}\x1b[0m"
    if markers:
        repo_part += (" " if repo_part else "") + "".join(markers)

    folder_seg = ""
    if cwd:
        if _is_at_repo_root(cwd, gi, repo_short):
            root_path = Path(str(gi.get("repo_root") or cwd))
            folder_txt = home_rel(str(root_path.parent))
        else:
            folder_txt = home_rel(cwd)
        if folder_txt:
            folder_seg = f"\x1b[{theme_color('folder_repo')}m📂 {folder_txt}\x1b[0m"

    return folder_seg, repo_part


def format_provider_glyph(provider: str) -> str:
    """Colored provider glyph (`✦` Google, `✴` Anthropic, `◎` OpenAI) for Row 1 / Row 2 identity separator."""
    theme = load_theme()
    default_glyph, default_ansi = PROVIDER_GLYPHS.get(provider, ("◎", "38;5;252"))
    glyph = str((theme.get("provider_glyphs") or {}).get(provider) or default_glyph)
    ansi = str((theme.get("colors") or {}).get(f"provider_{provider}") or default_ansi)
    return f"\x1b[{ansi}m{glyph}\x1b[0m"


def format_identity_slots(agent_slug: str, provider: str, hostname: str, cwd: str, gi: dict[str, Any]) -> list[str]:
    """Shared opening slots for AGY Row 1 & Claude Code Row 2: `[agent ✦ Host, folder, repo]` (no `|` after agent)."""
    agent_badge = format_agent_badge(agent_slug) if agent_slug else ""
    agent_seg = f"\x1b[{theme_color('agent')}m{agent_badge}\x1b[0m" if agent_badge else ""
    prov_seg = format_provider_glyph(provider)
    host_label = format_host(hostname)
    host_seg = f"\x1b[{theme_color('host')}m{host_label}\x1b[0m" if host_label else ""

    if agent_seg and host_seg:
        lead = f"{agent_seg} {prov_seg} {host_seg}"
    elif host_seg:
        lead = f"{prov_seg} {host_seg}"
    elif agent_seg:
        lead = f"{agent_seg} {prov_seg}"
    else:
        lead = ""

    folder_seg, repo_seg = format_folder_and_repo(cwd, gi)
    return [s for s in (lead, folder_seg, repo_seg) if s]


def format_token_metric(n: Any, color_key: str, prefix: str) -> str:
    """Format token counter in T1 muted teal: normal for bare/k, bold for M, inverted for B."""
    try:
        val = int(n)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    c = theme_color(color_key)
    if val >= 1_000_000_000:
        label = f"{prefix}{val / 1_000_000_000:.1f}B"
        return f"\x1b[48;5;{c};38;5;16;1m{label}\x1b[0m"
    if val >= 1_000_000:
        label = f"{prefix}{val / 1_000_000:.1f}M"
        return f"\x1b[38;5;{c};1m{label}\x1b[0m"
    if val >= 1_000:
        label = f"{prefix}{val / 1_000:.1f}k"
        return f"\x1b[38;5;{c}m{label}\x1b[0m"
    return f"\x1b[38;5;{c}m{prefix}{val}\x1b[0m"


# region - element colors
# .. Each element carries its own color so it is identifiable without reading it.
# .. Colors that ramp (context badge, weekly limit, +/- lines) mean state;
# .. orange (208/214) is reserved exclusively for weekly limit urgency.
# endregion
LINE1 = "{{ model }}{{ effort_icon }} {{ context_pct }}{{ user_turns|c('DC','🐯 ')|sep }} {{ assistant_msgs|c('BP','🤖 ') }}{{ top_tools|sep }}{{ started_ago|c('DGOLD','🕐 ')|sep }}{{ wall_time|c('GRAY3','⏱️ ')|sep }}{{ api_time|c('DPINK','⚙️ ')|sep }}"
LINE2 = "{{ cc_identity }}{{ lines_changed|sep }}{{ ov_score|sep }}{{ ov_recall|sep }}{{ ov_state|sep }}{{ ov_capture|sep }}"
LINE3 = "{{ cc_task_row }}"
LINE2_INDENT = ""

# region - tool icons
# .. Tools read as their action, not their name: a shell prompt for the shell, an
# .. open book for reading, a pencil for editing. Anything unmapped keeps its name.
# .. The caret is the one text glyph here, so it is painted white on black rather
# .. than inheriting whatever color wraps the group. MCP tools all read as one plug.
# endregion
SHELL_ICON = "❯"
MCP_ICON = "🔌"
DEFAULT_KIND_ICON = "🎯"
KIND_ICONS = {
    "feature": "✨",
    "problem": "🐛",
    "breakfix": "🩹",
    "chore": "🧹",
    "experiment": "🧪",
    "plan": "📐",
    "idea": "💡",
    "question": "❔",
    "ongoing": "♾️",
}
TOOL_ICONS = {
    "Bash": SHELL_ICON, "PowerShell": SHELL_ICON, "KillShell": SHELL_ICON, "BashOutput": SHELL_ICON,
    "code_execution": SHELL_ICON, "run_command": SHELL_ICON, "command_status": SHELL_ICON,
    "send_command_input": SHELL_ICON, "read_terminal": SHELL_ICON, "exec_command": SHELL_ICON,
    "shell_command": SHELL_ICON, "write_stdin": SHELL_ICON,
    "Read": "📖", "read_file": "📖", "view_file": "📖", "view_file_outline": "📖",
    "view_code_item": "📖", "view_image": "📖",
    "Edit": "✏️", "MultiEdit": "✏️", "edit_file": "✏️", "replace_file_content": "✏️",
    "multi_replace_file_content": "✏️", "apply_patch": "✏️",
    "Write": "📝", "write_file": "📝", "write_to_file": "📝", "delete_file": "📝", "move_file": "📝",
    "NotebookEdit": "📓", "NotebookRead": "📓",
    "Glob": "📁", "LS": "📁", "list_dir": "📁", "find_by_name": "📁",
    "Grep": "🔍", "grep_search": "🔍",
    "Artifact": "📦", "ArtifactData": "📦", "ArtifactCheck": "📦", "ArtifactComments": "📦",
    "SendUserFile": "📤",
    "Task": "👥", "Agent": "👥", "ListAgents": "👥", "TeamCreate": "👥", "TeamDelete": "👥",
    "invoke_subagent": "👥", "manage_subagents": "👥", "define_subagent": "👥", "swarm": "👥",
    "spawn_agent": "👥", "send_input": "👥", "wait_agent": "👥", "close_agent": "👥", "wait": "👥",
    "SubagentHandback": "🤝", "Workflow": "🔄", "run_workflow": "🔄",
    "TaskCreate": "☑️", "TaskGet": "☑️", "TaskList": "☑️", "TaskOutput": "☑️",
    "TaskStop": "☑️", "TaskUpdate": "☑️", "TodoWrite": "☑️", "TodoRead": "☑️",
    "update_steps": "☑️", "update_focus": "☑️", "manage_task": "☑️", "task_boundary": "☑️", "update_plan": "☑️",
    "SendMessage": "💬", "SendFeedback": "💬", "SendUserMessage": "💬", "send_message": "💬",
    "notify_user": "💬", "post_message": "💬", "read_board": "💬",
    "AskUserQuestion": "❓", "ask_question": "❓", "request_user_input": "❓",
    "PushNotification": "🔔", "ReadNotifications": "📬",
    "WebFetch": "🌐", "WebSearch": "🌐", "web_fetch": "🌐", "web_search": "🌐", "search_web": "🌐",
    "read_url_content": "🌐", "browser_subagent": "🌐",
    "ToolSearch": "🧰", "Skill": "🎓", "StructuredOutput": "🧾",
    "EnterPlanMode": "🗺️", "ExitPlanMode": "🗺️", "enter_plan_mode": "🗺️", "exit_plan_mode": "🗺️",
    "EnterWorktree": "⑂", "ExitWorktree": "⑂",
    "CronCreate": "⏰", "CronDelete": "⏰", "CronList": "⏰",
    "ScheduleWakeup": "⏰", "schedule": "⏰", "RemoteTrigger": "📡", "Monitor": "👁️",
    "LSP": "🧭", "Sleep": "💤", "Brief": "📋", "Config": "🔧", "SetGoal": "🎯",
    "Computer": "🖥️", "advisor": "🦉", "generate_image": "🎨",
    "ListMcpResourcesTool": MCP_ICON, "ReadMcpResourceTool": MCP_ICON,
    "ReadMcpResourceDirTool": MCP_ICON, "ListMcpResources": MCP_ICON, "ReadMcpResource": MCP_ICON,
}


def tool_icon(name: str) -> str:
    """Resolve any Claude Code, AGY CLI/IDE, Codex, or MCP tool name to its canonical icon."""
    clean = str(name or "").removeprefix("default_api:")
    if clean.startswith(("mcp__", "mcp_")):
        return MCP_ICON
    return TOOL_ICONS.get(clean, clean)


def format_top_tools(tools: Any, limit: int = 8, *, max_width: int | None = None, visible_len=None) -> str:
    """Shared top-tools formatter (Claude Code & AGY parity): `❯` white-on-black, counts GRAY3 `38;5;244`, up to `limit` icons."""
    from collections import Counter

    if not tools or not isinstance(tools, (Counter, dict)):
        return ""
    merged: Counter = Counter()
    for name, count in tools.items():
        merged[tool_icon(str(name))] += int(count)
    items: list[str] = []
    used = 0
    for icon, c in merged.most_common(limit):
        icon_fmt = f"\x1b[38;5;15;48;5;0m{icon}\x1b[0m" if icon == SHELL_ICON else icon
        part = f"{icon_fmt} \x1b[38;5;244m{c}\x1b[0m"
        if max_width is not None and visible_len is not None:
            pw = visible_len(part) + (1 if items else 0)
            if used + pw > max_width:
                break
            used += pw
        items.append(part)
    return " ".join(items)

# region - model colors
# .. Model carries its own colors: the model itself reads brighter than the
# .. style/window suffix trailing it, so the slash separates two weights.
# endregion
_MODEL = """
{% set name = (model.display_name | default('')).split('(')[0] | trim -%}
{% set lo = name | lower -%}
{% if 'opus' in lo -%}
  {% set short = 'O ' ~ name.split()[-1] -%}
{% elif 'sonnet' in lo -%}
  {% set short = 's ' ~ name.split()[-1] -%}
{% elif 'haiku' in lo -%}
  {% set short = 'h ' ~ name.split()[-1] -%}
{% else -%}
  {% set short = name -%}
{% endif -%}
{{ short | c('DW') -}}
{% if output_style is mapping and output_style.name and output_style.name != 'default' -%}
  {{ ('/' ~ (output_style.name[0] | upper)) | c('GRAY1') -}}
{% endif -%}
{% if context_window is mapping and context_window.context_window_size -%}
  {% if context_window.context_window_size >= 1000000 -%}
    {{ ('·' ~ (context_window.context_window_size // 1000000) ~ 'M') | c('GRAY1') -}}
  {%- else -%}
    {{ ('·' ~ (context_window.context_window_size // 1000) ~ 'k') | c('GRAY1') -}}
  {%- endif -%}
{% endif %}
"""

# region - context badge
# .. Context reads as a filled badge (black on color) rather than a bare number:
# .. the block of color is what catches the eye, the digits confirm it. Headroom
# .. left is what the gradient tracks, so the badge greens down as it fills.
# endregion
_CONTEXT_PCT = """
{% if context_window is mapping and context_window.used_percentage is not none -%}
  {% set p = context_window.used_percentage | int -%}
  {{ (' ' ~ p ~ '% ') | grad(100 - p, 0, 100, true) }}
{%- endif %}
"""

_LIMIT_5H = """
{% if rate_limits.five_hour.used_percentage is number -%}
  {% set left = (100 - rate_limits.five_hour.used_percentage) | round | int -%}
  {{ ('5h ' ~ left ~ '%') | c('DG' if left >= 50 else 'DY' if left >= 20 else 'DR') }}
{%- endif %}
"""

# region - weekly limit
# .. Weekly headroom and time until reset (legacy standalone template fallback).
# endregion
_LIMIT_7D = """
{% if not quota and rate_limits.seven_day.used_percentage is number -%}
  {% set left = (100 - rate_limits.seven_day.used_percentage) | round | int -%}
  {% set reset = rate_limits.seven_day.resets_at | time_left -%}
  {% set text = '📅 ' ~ left ~ '%' -%}
  {% if reset -%}{% set text = text ~ ' ↻' ~ reset -%}{% endif -%}
  {{ text | remaining(left) }}
{%- endif %}
"""

_QUOTA_ETA = """
{% if quota -%}
  {% if quota.formatted -%}{{ quota.formatted }}
  {%- elif quota.ansi -%}{{ quota.text | ansi(quota.ansi) }}
  {%- else -%}{{ quota.text | c({'red': 'DR', 'orange': 'BO', 'dim': 'GRAY3'}[quota.urgency]) }}{%- endif %}
{%- endif %}
"""

_EFFORT = """
{% if thinking is mapping and thinking.enabled is sameas false -%}
  {{ 'disabled' | effort_icon }}
{%- elif effort is mapping and effort.level -%}
  {{ effort.level | effort_icon }}
{%- endif %}
"""

# region - OV health
# .. Server reachability. Zero orange (208/214): green <250ms, yellow 250-1000ms, red >1s or error.
# endregion
_OV_STATE = """
{% if ov.health == 'ok' -%}
  {% set ms = (ov.latency_ms | default(0)) | int -%}
  {% if ms < 250 -%}{{ '⚡' | ansi('38;5;82;1') }}
  {%- elif ms < 700 -%}{{ '⚡' | ansi('38;5;220;1') }}
  {%- elif ms <= 1000 -%}{{ '⚡' | ansi('38;5;220') }}
  {%- else -%}{{ '⚡' | ansi('38;5;196;1') }}{%- endif -%}
  {{ (' ' ~ ms ~ 'ms') | c('GRAY3') }}
{%- elif ov.health == 'slow' -%}
  {{ '⚡' | ansi('38;5;196;1') }}{{ ' >1s' | c('GRAY3') }}
{%- elif ov.health -%}
  {{ '⚡' | ansi('38;5;196;1') }}{{ ' ✗' | c('GRAY3') }}
{%- endif %}
"""

_OV_RECALL = """
{% if ov.recall -%}
  {% if ov.recall.reason == 'ok' -%}
    {{ ('↩ ' ~ ov.recall.count) | c('DC') }}
  {%- elif ov.recall.reason == 'offline' -%}
    {{ '↩ ✗' | c('DR') }}
  {%- else -%}
    {{ '↩ 0' | c('GRAY2') }}
  {%- endif %}
{%- endif %}
"""

# region - OV recall score
# .. Top similarity among the memories the last recall injected. Its own segment so
# .. the number reads at a glance; the ramp says how good the match was.
# endregion
_OV_SCORE = """
{% if ov.recall and ov.recall.top_score -%}
  {% set s = ov.recall.top_score -%}
  {{ '🧠' | c('BC') }}{{ (' ' ~ ('%.2f' | format(s))[1:]) | grad(s) }}
{%- endif %}
"""

_LD_TASK = """
{% if ld and ld.agent_slug -%}{{ (ld.agent_slug | agent_badge) | ansi('38;5;87;1') -}}{% if ld.epic %}{{ ' ' }}{% endif -%}{% endif -%}
{% if ld and ld.epic -%}
  {% set icon = ld.kind_icon or '🎯' -%}
  {{ (icon ~ ' ' ~ ld.epic) | c('BG') -}}
  {% if ld.kind and not ld.kind_icon -%}{{ ('·' ~ ld.kind) | c('GRAY3') -}}{% endif -%}
  {% if ld.assignee -%}
    {% if ld.assignee_type == 'human' -%}{{ (' → 👤 ' ~ ld.assignee) | c('BP') -}}
    {%- else -%}{{ (' → ' ~ ld.assignee) | c('BP') -}}{% endif -%}
  {%- endif -%}
  {% if ld.extra -%}{{ (' +' ~ ld.extra) | c('GRAY2') -}}{% endif -%}
{%- endif %}
"""

_OV_CAPTURE = """
{% if ov.capture -%}
  {% if ov.capture.turns_failed -%}
    {{ ('✎ ✗' ~ ov.capture.turns_failed) | c('DR') }}
  {%- elif ov.capture.committed -%}
    {{ '✎ ✓' | c('DG') }}
  {%- elif ov.capture.pending_tokens and ov.capture.commit_threshold -%}
    {% set fill = 100 * ov.capture.pending_tokens // ov.capture.commit_threshold -%}
    {{ ('✎ ' ~ fill ~ '%') | grad(100 - fill, 0, 100) }}
  {%- endif %}
  {%- if ov.capture.commit_count %}{{ (' ·' ~ ov.capture.commit_count) | c('GRAY2') }}{% endif -%}
{%- endif %}
"""

_GIT_REMOTE = """
{% if git.remotes | length > 1 -%}
  {% for n, u in git.remotes -%}
    {{ n }}:{{ u }}{{ ' ' if not loop.last -}}
  {% endfor -%}
{% elif git.remotes | length == 1 -%}
  {{ git.remotes[0][1] -}}
{% else -%}
  {{ git.repo_name -}}
{% endif %}
"""

_TOKEN_SPEED = """
{% if cost is mapping and cost.total_api_duration_ms
   and context_window is mapping and context_window.total_output_tokens -%}
  {{ (context_window.total_output_tokens / (cost.total_api_duration_ms / 1000)) | round | int -}}
{% endif %}
"""

_API_EFFICIENCY = """
{% if cost is mapping and cost.total_duration_ms
   and cost.total_api_duration_ms -%}
  {{ (100 * cost.total_api_duration_ms / cost.total_duration_ms) | round | int -}}
{% endif %}
"""

TEMPLATES = {
    "model": _MODEL,
    "effort_icon": _EFFORT,
    "context_pct": _CONTEXT_PCT,
    "limit_5h": _LIMIT_5H,
    "limit_7d": _LIMIT_7D,
    "quota_eta": _QUOTA_ETA,
    "ov_state": _OV_STATE,
    "ov_recall": _OV_RECALL,
    "ov_score": _OV_SCORE,
    "ov_capture": _OV_CAPTURE,
    "ld_task": _LD_TASK,
    "tool_calls": "{{ tools | counter_sum }}",
    "top_tools": "{{ tools | top_tools(8) }}",
    "user_turns": "{{ counts.user | nonzero }}",
    "assistant_msgs": "{{ counts.assistant | nonzero }}",
    "project": "{{ project_name }}",
    "project_folder": "{{ project_folder | default('') }}",
    "hostname": "{{ hostname | default('') }}",
    "started_ago": "{{ tmeta.first_ts | ago }}",
    "api_time": "{{ (cost.total_api_duration_ms | ms) if cost is mapping else '' }}",
    "wall_time": "{{ (cost.total_duration_ms | ms) if cost is mapping else '' }}",
    "tokens_in": "{{ (context_window.total_input_tokens | tok) if context_window is mapping else '' }}",
    "tokens_out": "{{ (context_window.total_output_tokens | tok) if context_window is mapping else '' }}",
    "version": "{{ tmeta.version or version | default('') }}",
    "session_name": "{{ session_name | default('') }}",
    "errors": "{{ counts.errors | nonzero }}",
    "compactions": "{{ counts.compactions | nonzero }}",
    "subagents": "{{ subagents | nonzero }}",
    "git_remote": _GIT_REMOTE,
    "token_speed": _TOKEN_SPEED,
    "api_efficiency": _API_EFFICIENCY,
}
