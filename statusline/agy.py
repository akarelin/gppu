"""Width-aware 2-line ANSI status bar renderer for Antigravity CLI (`--agy`)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import socket
import sys
import threading
from typing import Any

from statusline.cache import cached
from statusline.ld_task import ld_task_stats
from statusline.ov import ov_stats
from statusline.quota_push import quota_eta
from statusline.stats import git_info
from statusline.templates import DEFAULT_KIND_ICON, GIT_TTL, OV_TTL

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_SEP = " \x1b[38;5;240m|\x1b[0m "


def _home_rel(raw_dir: str) -> str:
    if not raw_dir:
        return ""
    home = str(Path.home()).replace("\\", "/")
    norm = raw_dir.replace("\\", "/")
    if norm.lower().startswith(home.lower()):
        return "~" + norm[len(home):]
    return norm


def _visible_len(text: str) -> int:
    plain = _ANSI_RE.sub("", text)
    width = 0
    for ch in plain:
        cp = ord(ch)
        if ch == "\ufe0f":
            continue
        if cp >= 0x1F300 or (0x2600 <= cp <= 0x27BF):
            width += 2
        else:
            width += 1
    return width


def _truncate(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1].rstrip() + "…"


def _fmt_tok(n: Any) -> str:
    try:
        val = int(n)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    if val >= 1_000_000:
        return f"{val / 1_000_000:.1f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}k"
    return str(val)


def _fmt_workspace(data: dict[str, Any], include_folder: bool = True) -> str:
    ws = data.get("workspace") or {}
    cwd = str(ws.get("project_dir") or ws.get("current_dir") or data.get("cwd") or "").strip()
    if not cwd:
        return ""
    p = Path(cwd)
    name = p.name
    parent = p.parent
    if not name:
        return f"\x1b[38;5;220;1m{_home_rel(str(p))}\x1b[0m"
    out = f"\x1b[38;5;220;1m{name}\x1b[0m"
    if include_folder:
        folder = _home_rel(str(parent))
        if folder and folder != _home_rel(str(p)):
            out += f" \x1b[38;5;244m📂 {folder}\x1b[0m"
    return out


def _fmt_git_remote(gi: dict[str, Any]) -> str:
    remotes = gi.get("remotes")
    if isinstance(remotes, list) and remotes:
        if len(remotes) == 1:
            remote = str(remotes[0][1])
        else:
            remote = " ".join(f"{name}:{url}" for name, url in remotes)
    else:
        remote = str(gi.get("remote") or gi.get("repo_name") or "").strip()
    return f"\x1b[38;5;75m{remote}\x1b[0m" if remote else ""


def _fmt_git_branch(gi: dict[str, Any]) -> str:
    branch = str(gi.get("branch") or "").strip()
    if not branch:
        return ""
    markers: list[str] = []
    if gi.get("dirty"):
        markers.append("\x1b[38;5;196m*\x1b[0m")
    if gi.get("ahead"):
        markers.append(f"\x1b[38;5;82m↑{gi['ahead']}\x1b[0m")
    if gi.get("behind"):
        markers.append(f"\x1b[38;5;196m↓{gi['behind']}\x1b[0m")
    if gi.get("stash"):
        markers.append(f"\x1b[38;5;135m≡{gi['stash']}\x1b[0m")
    out = f"\x1b[38;5;220m{branch}\x1b[0m"
    if markers:
        out += " " + "".join(markers)
    return out


def _fmt_tokens(data: dict[str, Any]) -> str:
    ctx = data.get("context_window") or {}
    if not isinstance(ctx, dict):
        return ""
    parts: list[str] = []
    tok_in = _fmt_tok(ctx.get("total_input_tokens"))
    tok_out = _fmt_tok(ctx.get("total_output_tokens"))
    if tok_in:
        parts.append(f"\x1b[38;5;117m↓{tok_in}\x1b[0m")
    if tok_out:
        parts.append(f"\x1b[38;5;215m↑{tok_out}\x1b[0m")
    usage = ctx.get("current_usage") or {}
    if isinstance(usage, dict):
        cr = _fmt_tok(usage.get("cache_read_input_tokens"))
        if cr:
            parts.append(f"\x1b[38;5;45mr:{cr}\x1b[0m")
    return " ".join(parts)


def _fmt_activity(data: dict[str, Any]) -> str:
    parts: list[str] = []
    subagents = data.get("subagents")
    if isinstance(subagents, list) and subagents:
        running = sum(1 for s in subagents if isinstance(s, dict) and s.get("status") == "running")
        label = f"{running}/{len(subagents)}" if running else str(len(subagents))
        parts.append(f"\x1b[38;5;141m👥 {label}\x1b[0m")
    elif isinstance(subagents, int) and subagents > 0:
        parts.append(f"\x1b[38;5;141m👥 {subagents}\x1b[0m")
    task_count = data.get("task_count")
    if isinstance(task_count, int) and task_count > 0:
        parts.append(f"\x1b[38;5;214m⚙️ {task_count}\x1b[0m")
    artifact_count = data.get("artifact_count")
    if isinstance(artifact_count, int) and artifact_count > 0:
        parts.append(f"\x1b[38;5;111m📦 {artifact_count}\x1b[0m")
    cost = data.get("cost")
    if isinstance(cost, dict):
        usd = cost.get("total_usd")
        if isinstance(usd, (int, float)) and usd >= 0.01:
            parts.append(f"\x1b[38;5;244m${usd:.2f}\x1b[0m")
    return " ".join(parts)


def _fmt_ov(ov: dict[str, Any]) -> str:
    if not ov:
        return ""
    parts: list[str] = []
    recall = ov.get("recall")
    if isinstance(recall, dict):
        top = recall.get("top_score")
        if isinstance(top, (int, float)) and top > 0:
            parts.append(f"\x1b[38;5;51m🧠\x1b[0m \x1b[38;5;82m{f'{top:.2f}'[1:]}\x1b[0m")
        reason = recall.get("reason")
        if reason == "ok":
            parts.append(f"\x1b[38;5;45m↩ {recall.get('count', 0)}\x1b[0m")
        elif reason == "offline":
            parts.append("\x1b[38;5;196m↩ ✗\x1b[0m")
    health = ov.get("health")
    if health == "ok":
        ms = int(ov.get("latency_ms") or 0)
        bolt_color = "82" if ms < 250 else ("220" if ms < 700 else "208")
        parts.append(f"\x1b[38;5;{bolt_color};1m⚡\x1b[0m \x1b[38;5;244m{ms}ms\x1b[0m")
    elif health == "slow":
        parts.append("\x1b[38;5;208;1m⚡\x1b[0m \x1b[38;5;244m>1s\x1b[0m")
    elif health:
        parts.append("\x1b[38;5;196;1m⚡\x1b[0m \x1b[38;5;244m✗\x1b[0m")
    return " ".join(parts)


def _fmt_quota_eta(quota: dict[str, Any]) -> str:
    color = {"red": "196;1", "orange": "214", "dim": "244"}
    return f"\x1b[38;5;{color[quota['urgency']]}m{quota['text']}\x1b[0m" if quota else ""


def _fmt_ld_task(ld: dict[str, Any], max_width: int) -> str:
    if not ld or (not ld.get("epic") and not ld.get("title")):
        return ""
    icon = ld.get("kind_icon") or DEFAULT_KIND_ICON
    path_epic = str(ld.get("path_epic") or "").strip()
    project = str(ld.get("project") or "").strip()
    title = str(ld.get("title") or "").strip()
    fallback_epic = str(ld.get("epic") or "").strip()

    suffix = ""
    if ld.get("kind") and not ld.get("kind_icon"):
        suffix += f"\x1b[90m·{ld['kind']}\x1b[0m"
    if ld.get("extra"):
        suffix += f"\x1b[90m +{ld['extra']}\x1b[0m"

    fixed_w = 3 + _visible_len(suffix)
    avail = max(12, max_width - fixed_w)

    if path_epic and project and title:
        prefix = f"{path_epic} › {project}"
        if len(prefix) + 3 + 12 <= avail:
            rem = avail - len(prefix) - 3
            body = f"\x1b[92m{icon} {prefix}\x1b[0m\x1b[90m · \x1b[0m\x1b[38;5;157m{_truncate(title, rem)}\x1b[0m"
        else:
            body = f"\x1b[92m{icon} {_truncate(prefix, avail)}\x1b[0m"
    elif path_epic and title:
        if len(path_epic) + 3 + 12 <= avail:
            rem = avail - len(path_epic) - 3
            body = f"\x1b[92m{icon} {path_epic}\x1b[0m\x1b[90m · \x1b[0m\x1b[38;5;157m{_truncate(title, rem)}\x1b[0m"
        else:
            body = f"\x1b[92m{icon} {_truncate(path_epic, avail)}\x1b[0m"
    else:
        label = title or fallback_epic
        body = f"\x1b[92m{icon} {_truncate(label, avail)}\x1b[0m"
    return body + suffix


def _fmt_ld_row(ld: dict[str, Any], conv_title: str, budget: int) -> str:
    sep_w = 3
    agent_slug = str(ld.get("agent_slug") or "").strip() if isinstance(ld, dict) else ""
    agent_seg = f"\x1b[38;5;141;1m🤖 {agent_slug}\x1b[0m" if agent_slug else ""

    if ld.get("ignored") and not agent_slug:
        segs = ["\x1b[38;5;244m○ LD ignored\x1b[0m"]
        if conv_title:
            rem = max(12, budget - _visible_len(segs[0]) - sep_w - 3)
            segs.append(f"\x1b[38;5;244m💬 {_truncate(conv_title, rem)}\x1b[0m")
        return _SEP.join(segs)

    if not ld or (not ld.get("epic") and not ld.get("title")):
        if agent_seg:
            segs = [agent_seg]
            if conv_title:
                rem = max(12, budget - _visible_len(agent_seg) - sep_w - 3)
                segs.append(f"\x1b[38;5;244m💬 {_truncate(conv_title, rem)}\x1b[0m")
            return _SEP.join(segs)
        segs = ["\x1b[38;5;214m🔗 LD unbound\x1b[0m"]
        if conv_title:
            rem = max(12, budget - _visible_len(segs[0]) - sep_w - 3)
            segs.append(f"\x1b[38;5;244m💬 {_truncate(conv_title, rem)}\x1b[0m")
        return _SEP.join(segs)

    meta_segs: list[str] = []

    state = str(ld.get("work_state") or "").lower()
    if state == "blocked":
        reason = str(ld.get("blocker_reason") or "").strip()
        label = f"⛔ blocked: {_truncate(reason, 28)}" if reason else "⛔ blocked"
        meta_segs.append(f"\x1b[38;5;196;1m{label}\x1b[0m")
    elif state in ("suspended", "paused"):
        meta_segs.append("\x1b[38;5;220m⏸ paused\x1b[0m")
    elif state == "planned":
        meta_segs.append("\x1b[38;5;244m○ planned\x1b[0m")
    elif state == "completed":
        meta_segs.append("\x1b[38;5;82m✓ done\x1b[0m")

    assignee = str(ld.get("assignee") or "").strip()
    atype = str(ld.get("assignee_type") or "").lower()
    waiting_on = str(ld.get("waiting_on") or "").strip()
    is_self_harness = atype != "human" and assignee.lower() in {
        "antigravity",
        "agy",
        "agent/agy",
        "agent/antigravity",
    }
    is_self_agent = bool(agent_slug and assignee.lower() == agent_slug.lower())
    if assignee and not is_self_harness and not is_self_agent:
        if atype == "human":
            prefix = "→ 👤 " if agent_slug else "👤 "
            a_seg = f"\x1b[38;5;220;1m{prefix}{assignee}\x1b[0m"
        else:
            a_seg = f"\x1b[38;5;141m→ {assignee}\x1b[0m"
        if waiting_on:
            a_seg += f" \x1b[38;5;214m⏳ {_truncate(waiting_on, 28)}\x1b[0m"
        meta_segs.append(a_seg)
    elif waiting_on:
        meta_segs.append(f"\x1b[38;5;214m⏳ {_truncate(waiting_on, 28)}\x1b[0m")

    counts: list[str] = []
    tot_files = int(ld.get("total_files") or 0)
    chg_files = int(ld.get("changed_files") or 0)
    if tot_files > 0:
        f_txt = f"{chg_files}/{tot_files}" if chg_files else str(tot_files)
        counts.append(f"\x1b[38;5;111m📄 {f_txt}\x1b[0m")
    tot_sess = int(ld.get("total_sessions") or 0)
    if tot_sess > 1:
        counts.append(f"\x1b[38;5;244m💬 {tot_sess}s\x1b[0m")
    children = int(ld.get("child_count") or 0)
    if children > 0:
        counts.append(f"\x1b[38;5;244m↳ {children}\x1b[0m")
    if counts:
        meta_segs.append(" ".join(counts))

    axes = [str(a).strip() for a in (ld.get("axes") or []) if str(a).strip()]
    theme = str(ld.get("theme") or "").strip()
    tags = axes + ([theme] if theme and theme not in axes else [])
    if tags:
        meta_segs.append(f"\x1b[38;5;75m🏷️ {', '.join(tags[:3])}\x1b[0m")

    extra = int(ld.get("extra") or 0)
    siblings = ld.get("siblings") or []
    sib_seg = ""
    if extra > 0:
        if siblings:
            sib_seg = f"\x1b[38;5;244m+{extra} ({_truncate(str(siblings[0]), 26)})\x1b[0m"
        else:
            sib_seg = f"\x1b[38;5;244m+{extra}\x1b[0m"
        meta_segs.append(sib_seg)

    agent_w = (_visible_len(agent_seg) + sep_w) if agent_seg else 0
    inner_budget = max(24, budget - agent_w)
    min_primary = min(64, max(24, inner_budget // 2))
    chosen_meta: list[str] = []
    meta_w = 0
    for seg in meta_segs:
        w = _visible_len(seg) + sep_w
        if min_primary + meta_w + w <= inner_budget:
            chosen_meta.append(seg)
            meta_w += w
        elif seg == sib_seg and extra > 0:
            short_sib = f"\x1b[38;5;244m+{extra}\x1b[0m"
            sw = _visible_len(short_sib) + sep_w
            if min_primary + meta_w + sw <= inner_budget:
                chosen_meta.append(short_sib)
                meta_w += sw

    primary_budget = max(16, inner_budget - meta_w)
    primary_ld = {**ld, "extra": 0}
    primary = _fmt_ld_task(primary_ld, primary_budget)
    parts = [s for s in (agent_seg, primary, *chosen_meta) if s]
    return _SEP.join(parts)


def _get_git(cwd: str) -> dict[str, Any]:
    if not cwd:
        return {}
    return cached(f"git:{cwd}", GIT_TTL, lambda: git_info(cwd))


def _get_ov(session_id: str) -> dict[str, Any]:
    return ov_stats(session_id, OV_TTL)


def _run_parallel(*funcs):
    """Run callables concurrently in threads, returning results in order."""
    results: list[Any] = [None] * len(funcs)
    errors: list[BaseException | None] = [None] * len(funcs)

    def _worker(idx: int, fn) -> None:
        try:
            results[idx] = fn()
        except BaseException as exc:
            errors[idx] = exc

    threads = [threading.Thread(target=_worker, args=(i, fn)) for i, fn in enumerate(funcs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for exc in errors:
        if exc is not None:
            raise exc
    return results


def format_agy_line(data: dict[str, Any]) -> str:
    """Format a 2-line width-aware ANSI status bar for Antigravity CLI.

    Row 1: Workspace, hours to the 5% quota floor, host, git, tokens, activity, OpenViking health/recall.
    Row 2: Full-width Linked Data task row (hierarchy, full title, state, assignee, files, siblings).
    """
    terminal_width = int(data.get("terminal_width") or 140)
    budget = max(50, terminal_width - 2)
    sep_w = 3

    session_id = str(data.get("session_id") or data.get("conversation_id") or "").strip()
    ws = data.get("workspace") or {}
    cwd = str(ws.get("current_dir") or ws.get("project_dir") or data.get("cwd") or "").strip()

    ws_seg = _fmt_workspace(data, include_folder=True)
    gi, ov, ld = _run_parallel(
        (lambda: _get_git(cwd)) if cwd else (lambda: {}),
        lambda: _get_ov(session_id),
        lambda: ld_task_stats(session_id, hydrate=True),
    )

    git_branch_seg = _fmt_git_branch(gi)
    git_remote_seg = _fmt_git_remote(gi)
    tokens_seg = _fmt_tokens(data)
    activity_seg = _fmt_activity(data)
    hostname = socket.gethostname()
    host_seg = f"\x1b[38;5;135m💻 {hostname}\x1b[0m" if hostname else ""
    ov_seg = _fmt_ov(ov)
    quota_seg = _fmt_quota_eta(quota_eta("google"))

    if _visible_len(ws_seg) > budget // 3:
        ws_seg = _fmt_workspace(data, include_folder=False)

    core_right = [s for s in (quota_seg, git_branch_seg, host_seg) if s]
    optional_right = [s for s in (git_remote_seg, tokens_seg, activity_seg, ov_seg) if s]

    used = _visible_len(ws_seg) if ws_seg else 0
    chosen_right: list[str] = []
    for seg in core_right:
        w = _visible_len(seg) + (sep_w if (used > 0 or chosen_right) else 0)
        if used + w <= budget or not chosen_right:
            chosen_right.append(seg)
            used += w
    for seg in optional_right:
        w = _visible_len(seg) + (sep_w if (used > 0 or chosen_right) else 0)
        if used + w <= budget:
            chosen_right.append(seg)
            used += w

    ordered_right = [
        s for s in (quota_seg, host_seg, git_remote_seg, git_branch_seg, tokens_seg, activity_seg, ov_seg)
        if s in chosen_right
    ]
    row1_segs = [s for s in (ws_seg, *ordered_right) if s]
    row1 = _SEP.join(row1_segs)

    conv_title = str(data.get("conversation_title") or "").strip()
    row2 = _fmt_ld_row(ld, conv_title, budget)

    return "\n".join(line for line in (row1, row2) if line)


def run_agy() -> None:
    if sys.stdin is None or sys.stdin.isatty():
        return
    raw = sys.stdin.read().lstrip("\ufeff")
    if not raw.strip():
        return
    try:
        data = json.loads(raw)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    out = format_agy_line(data)
    if out:
        print(out, flush=True)
