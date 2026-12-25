"""Width-aware 2-line ANSI status bar renderer for Antigravity CLI (`--agy`)."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import socket
import sys
import threading
import time
from typing import Any

from statusline.cache import agy_transcript_path, cached, transcript_stats_cached
from statusline.ld_task import ld_task_stats
from statusline.ov import ov_stats
from statusline.quota_push import quota_eta
from statusline.stats import git_info
from statusline.templates import (
    DEFAULT_KIND_ICON,
    GIT_TTL,
    JSONL_TTL,
    OV_TTL,
    format_agent_badge,
    format_folder_and_repo,
    format_host,
    format_identity_slots,
    format_token_metric,
    format_top_tools,
    home_rel,
    theme_color,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_SEP = " \x1b[38;5;240m|\x1b[0m "


_home_rel = home_rel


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


def _fmt_folder_and_repo(cwd: str, gi: dict[str, Any]) -> tuple[str, str]:
    return format_folder_and_repo(cwd, gi)


def _fmt_tokens(data: dict[str, Any]) -> str:
    ctx = data.get("context_window") or {}
    if not isinstance(ctx, dict):
        return ""
    parts: list[str] = []
    tok_in = format_token_metric(ctx.get("total_input_tokens"), "tok_in", "↓")
    tok_out = format_token_metric(ctx.get("total_output_tokens"), "tok_out", "↑")
    if tok_in:
        parts.append(tok_in)
    if tok_out:
        parts.append(tok_out)
    usage = ctx.get("current_usage") or {}
    if isinstance(usage, dict):
        cr = format_token_metric(usage.get("cache_read_input_tokens"), "tok_cache", "r:")
        if cr:
            parts.append(cr)
    return " ".join(parts)


def _fmt_ago(val: str) -> str:
    if not val:
        return ""
    try:
        dt = datetime.strptime(val.rstrip("Z").split(".")[0].split("+")[0], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return ""
    s = max(0, int(time.time() - dt.replace(tzinfo=timezone.utc).timestamp()))
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m:02d}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d{h}h" if h else f"{d}d"


def _fmt_turns(counts: dict[str, Any]) -> str:
    parts: list[str] = []
    u = int(counts.get("user") or 0)
    a = int(counts.get("assistant") or 0)
    if u > 0:
        parts.append(f"\x1b[36m🐯 {u}\x1b[0m")
    if a > 0:
        parts.append(f"\x1b[1;35m🤖 {a}\x1b[0m")
    return " ".join(parts)


def _fmt_top_tools(tools: Counter, limit: int = 8, max_width: int | None = None) -> str:
    return format_top_tools(tools, limit=limit, max_width=max_width, visible_len=_visible_len)


def _fmt_started(tmeta: dict[str, Any]) -> str:
    ago = _fmt_ago(str(tmeta.get("first_ts") or ""))
    return f"\x1b[38;5;178m🕐 {ago}\x1b[0m" if ago else ""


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
        if ms < 250:
            bolt_c = theme_color("ov_bolt_fast")
        elif ms < 700:
            bolt_c = theme_color("ov_bolt_mid")
        elif ms <= 1000:
            bolt_c = theme_color("ov_bolt_warm")
        else:
            bolt_c = theme_color("ov_bolt_slow")
        parts.append(f"\x1b[{bolt_c}m⚡\x1b[0m \x1b[38;5;244m{ms}ms\x1b[0m")
    elif health == "slow":
        parts.append(f"\x1b[{theme_color('ov_bolt_slow')}m⚡\x1b[0m \x1b[38;5;244m>1s\x1b[0m")
    elif health:
        parts.append(f"\x1b[{theme_color('ov_bolt_slow')}m⚡\x1b[0m \x1b[38;5;244m✗\x1b[0m")
    return " ".join(parts)


def _fmt_quota_eta(quota: dict[str, Any]) -> str:
    if not quota:
        return ""
    formatted = quota.get("formatted")
    if formatted:
        return str(formatted)
    ansi = quota.get("ansi")
    if ansi:
        return f"\x1b[{ansi}m{quota['text']}\x1b[0m"
    color = {"red": "196;1", "orange": "214", "dim": "244"}
    return f"\x1b[38;5;{color[quota['urgency']]}m{quota['text']}\x1b[0m"


def _ld_task_prefix_candidates(path_epic: str, project: str) -> list[str]:
    """Container prefixes from richest to bare, for progressive shortening before truncating title."""
    candidates: list[str] = []
    if path_epic and project:
        candidates.append(f"{path_epic} › {project}")
        candidates.append(project)
        if " › " in project:
            leaf = project.rsplit(" › ", 1)[-1].strip()
            if leaf and leaf not in candidates:
                candidates.append(leaf)
    elif path_epic:
        candidates.append(path_epic)
    candidates.append("")
    return candidates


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

    fixed_w = _visible_len(icon) + 1 + _visible_len(suffix)
    avail = max(8, max_width - fixed_w)

    if title:
        title_w = _visible_len(title)
        for prefix in _ld_task_prefix_candidates(path_epic, project):
            if prefix:
                if _visible_len(prefix) + 3 + title_w <= avail:
                    body = f"\x1b[92m{icon} {prefix}\x1b[0m\x1b[90m · \x1b[0m\x1b[38;5;157m{title}\x1b[0m"
                    return body + suffix
            elif title_w <= avail:
                body = f"\x1b[92m{icon} {title}\x1b[0m"
                return body + suffix
        body = f"\x1b[92m{icon} {_truncate(title, avail)}\x1b[0m"
        return body + suffix

    label = f"{path_epic} › {project}" if (path_epic and project) else (path_epic or fallback_epic)
    body = f"\x1b[92m{icon} {_truncate(label, avail)}\x1b[0m"
    return body + suffix


def _fmt_ld_row(ld: dict[str, Any], conv_title: str, budget: int, quota_seg: str = "") -> str:
    """Row 2: `limit` FIRST at col 0, then task, icon-only state, compact assignee, optional counts/siblings."""
    sep_w = 3
    agent_slug = str(ld.get("agent_slug") or "").strip() if isinstance(ld, dict) else ""
    lead_w = (_visible_len(quota_seg) + sep_w) if quota_seg else 0

    if ld.get("ignored") and not agent_slug:
        segs = [s for s in (quota_seg, "\x1b[38;5;244m○ LD ignored\x1b[0m") if s]
        if conv_title:
            used = sum(_visible_len(s) for s in segs) + sep_w * len(segs)
            rem = budget - used - 3
            if rem >= 10:
                segs.append(f"\x1b[38;5;244m💬 {_truncate(conv_title, rem)}\x1b[0m")
        return _SEP.join(segs)

    if not ld or (not ld.get("epic") and not ld.get("title")):
        segs = [s for s in (quota_seg,) if s]
        if not agent_slug:
            segs.append(f"\x1b[{theme_color('no_task')}m○ No task\x1b[0m")
        if conv_title:
            used = sum(_visible_len(s) for s in segs) + (sep_w * len(segs) if segs else 0)
            rem = budget - used - 3
            if rem >= 10:
                segs.append(f"\x1b[38;5;244m💬 {_truncate(conv_title, rem)}\x1b[0m")
        return _SEP.join(segs)

    icon = ld.get("kind_icon") or DEFAULT_KIND_ICON
    kind_suffix_w = _visible_len(f"·{ld['kind']}") if (ld.get("kind") and not ld.get("kind_icon")) else 0
    fixed_primary_w = _visible_len(icon) + 1 + kind_suffix_w
    path_epic = str(ld.get("path_epic") or "").strip()
    project = str(ld.get("project") or "").strip()
    title = str(ld.get("title") or "").strip()
    bare_label = title or str(ld.get("epic") or "").strip()
    bare_primary_w = fixed_primary_w + _visible_len(bare_label)
    min_title_w = min(bare_primary_w, 18)

    inner_budget = max(16, budget - lead_w)

    chosen_meta: list[str] = []
    meta_w = 0

    # Tier 1: icon-only work state FIRST (icon replaces word — NEVER repeat "blocked"/"paused"/"done"/"planned").
    state = str(ld.get("work_state") or "").lower()
    state_compact = ""
    reason = str(ld.get("blocker_reason") or "").strip()
    if state == "blocked":
        state_compact = "\x1b[38;5;196;1m⛔\x1b[0m"
    elif state in ("suspended", "paused"):
        state_compact = "\x1b[38;5;220m⏸\x1b[0m"
    elif state == "planned":
        state_compact = "\x1b[38;5;244m○\x1b[0m"
    elif state == "completed":
        state_compact = "\x1b[38;5;82m✓\x1b[0m"

    state_idx: int | None = None
    if state_compact and min_title_w + _visible_len(state_compact) + sep_w <= inner_budget:
        state_idx = len(chosen_meta)
        chosen_meta.append(state_compact)
        meta_w += _visible_len(state_compact) + sep_w

    # Tier 2: compact assignee (`→ ld-dev` / `→ 👤 Alex`) BEFORE expanding blocker reason or waiting_on.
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
    assignee_compact = ""
    if assignee and not is_self_harness and not is_self_agent:
        if atype == "human":
            prefix = "→ 👤 " if agent_slug else "👤 "
            assignee_compact = f"\x1b[38;5;220;1m{prefix}{assignee}\x1b[0m"
        else:
            assignee_compact = f"\x1b[38;5;141m→ {assignee}\x1b[0m"

    assignee_idx: int | None = None
    if assignee_compact:
        acw = _visible_len(assignee_compact) + sep_w
        if bare_primary_w + meta_w + acw <= inner_budget:
            assignee_idx = len(chosen_meta)
            chosen_meta.append(assignee_compact)
            meta_w += acw

    # Tier 2b: expand blocker_reason and waiting_on ONLY when room remains after full title + compact state + assignee.
    if state_idx is not None and state == "blocked" and reason:
        full_blocked = f"\x1b[38;5;196;1m⛔ {_truncate(reason, 28)}\x1b[0m"
        delta = _visible_len(full_blocked) - _visible_len(chosen_meta[state_idx])
        if bare_primary_w + meta_w + delta <= inner_budget:
            chosen_meta[state_idx] = full_blocked
            meta_w += delta

    if waiting_on:
        wait_part = f"\x1b[{theme_color('waiting_on')}m⏳ {_truncate(waiting_on, 28)}\x1b[0m"
        if assignee_idx is not None:
            expanded = f"{chosen_meta[assignee_idx]} {wait_part}"
            delta = _visible_len(expanded) - _visible_len(chosen_meta[assignee_idx])
            if bare_primary_w + meta_w + delta <= inner_budget:
                chosen_meta[assignee_idx] = expanded
                meta_w += delta
        elif not assignee_compact:
            ww = _visible_len(wait_part) + sep_w
            if bare_primary_w + meta_w + ww <= inner_budget:
                chosen_meta.append(wait_part)
                meta_w += ww

    # Tier 3: vanity counts / tags / sibling summary (dropped before truncating title or compact container prefix).
    vanity_segs: list[tuple[str, str]] = []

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
        vanity_segs.append((" ".join(counts), ""))

    axes = [str(a).strip() for a in (ld.get("axes") or []) if str(a).strip()]
    theme = str(ld.get("theme") or "").strip()
    tags = axes + ([theme] if theme and theme not in axes else [])
    if tags:
        vanity_segs.append((f"\x1b[38;5;75m🏷️ {', '.join(tags[:3])}\x1b[0m", ""))

    extra = int(ld.get("extra") or 0)
    siblings = ld.get("siblings") or []
    if extra > 0:
        short_sib = f"\x1b[38;5;244m+{extra}\x1b[0m"
        full_sib = (
            f"\x1b[38;5;244m+{extra} ({_truncate(str(siblings[0]), 26)})\x1b[0m"
            if siblings
            else short_sib
        )
        vanity_segs.append((full_sib, short_sib if full_sib != short_sib else ""))

    vanity_primary_w = bare_primary_w
    if title:
        short_prefix = project.rsplit(" › ", 1)[-1].strip() if project else path_epic
        if short_prefix:
            cand_w = fixed_primary_w + _visible_len(short_prefix) + 3 + _visible_len(title)
            if cand_w + meta_w <= inner_budget:
                vanity_primary_w = cand_w

    for full_seg, fallback_seg in vanity_segs:
        w = _visible_len(full_seg) + sep_w
        if vanity_primary_w + meta_w + w <= inner_budget:
            chosen_meta.append(full_seg)
            meta_w += w
        elif fallback_seg:
            sw = _visible_len(fallback_seg) + sep_w
            if vanity_primary_w + meta_w + sw <= inner_budget:
                chosen_meta.append(fallback_seg)
                meta_w += sw

    primary_budget = max(12, inner_budget - meta_w)
    primary_ld = {**ld, "extra": 0}
    primary = _fmt_ld_task(primary_ld, primary_budget)
    parts = [s for s in (quota_seg, primary, *chosen_meta) if s]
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

    Row 1: `agent | Host | folder | repo`, then optional `tokens | activity | OV`.
    Row 2: Weekly `7d` limit FIRST at col 0, then `task | state | assignee | counts/siblings`.
    """
    terminal_width = int(data.get("terminal_width") or 140)
    budget = max(50, terminal_width - 2)
    sep_w = 3

    session_id = str(data.get("session_id") or data.get("conversation_id") or "").strip()
    ws = data.get("workspace") or {}
    cwd = str(ws.get("current_dir") or ws.get("project_dir") or data.get("cwd") or "").strip()

    tpath = agy_transcript_path(session_id, str(data.get("transcript_path") or ""))
    gi, ov, ld, tstats = _run_parallel(
        (lambda: _get_git(cwd)) if cwd else (lambda: {}),
        lambda: _get_ov(session_id),
        lambda: ld_task_stats(session_id, hydrate=True),
        (lambda: transcript_stats_cached(tpath, JSONL_TTL)) if tpath else (lambda: (Counter(), {}, {}, 0)),
    )
    tools, counts, tmeta, _sub_cnt = tstats

    agent_slug = str(ld.get("agent_slug") or "").strip() if isinstance(ld, dict) else ""
    core_segs = format_identity_slots(agent_slug, "google", socket.gethostname(), cwd, gi)

    tokens_seg = _fmt_tokens(data)
    turns_seg = _fmt_turns(counts)
    started_seg = _fmt_started(tmeta)
    ov_seg = _fmt_ov(ov)

    used = sum(_visible_len(s) for s in core_segs) + (sep_w * (len(core_segs) - 1) if len(core_segs) > 1 else 0)
    chosen_right: list[str] = []
    for seg in (tokens_seg, turns_seg):
        if not seg:
            continue
        w = _visible_len(seg) + (sep_w if (used > 0 or chosen_right) else 0)
        if used + w <= budget:
            chosen_right.append(seg)
            used += w

    # Fit up to 8 distinct top tool icons into the remaining width budget.
    if tools:
        avail_tools = budget - used - (sep_w if (used > 0 or chosen_right) else 0)
        if avail_tools >= 4:
            top_tools_seg = _fmt_top_tools(tools, limit=8, max_width=avail_tools)
            if top_tools_seg:
                chosen_right.append(top_tools_seg)
                used += _visible_len(top_tools_seg) + (sep_w if (used > 0 or len(chosen_right) > 1) else 0)

    for seg in (started_seg, ov_seg):
        if not seg:
            continue
        w = _visible_len(seg) + (sep_w if (used > 0 or chosen_right) else 0)
        if used + w <= budget:
            chosen_right.append(seg)
            used += w

    row1 = _SEP.join([*core_segs, *chosen_right])

    quota_seg = _fmt_quota_eta(quota_eta("google"))
    conv_title = str(data.get("conversation_title") or "").strip()
    row2 = _fmt_ld_row(ld, conv_title, budget, quota_seg=quota_seg)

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
