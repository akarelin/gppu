"""Codex MCP status line provider (`--codex-mcp`) over JSON-RPC stdio."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import sys
import time
from typing import Any

from statusline.ld_task import ld_task_stats
from statusline.quota_push import format_safe_weekly_limit, quota_eta
from statusline.templates import DEFAULT_KIND_ICON, format_agent_badge, format_host, shorten_git_remote

CODEX_SERVER_NAME = "ld-statusline"
CODEX_RESOURCE_URI = "ui://ld-statusline/footer"
CODEX_TOOL = {
    "name": "statusline",
    "title": "Linked Data Status Line",
    "description": "Show the active Linked Data epic and task kind alongside Codex thread status.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "openai/ui": {
            "entrypoints": [{"type": "statusline", "resourceUri": CODEX_RESOURCE_URI}]
        }
    },
}


def _home_rel(raw_dir: str) -> str:
    if not raw_dir:
        return ""
    home = str(Path.home()).replace("\\", "/")
    norm = raw_dir.replace("\\", "/")
    if norm.lower().startswith(home.lower()):
        return "~" + norm[len(home):]
    return norm


def _time_left(resets_at: Any) -> str:
    if not resets_at:
        return ""
    try:
        seconds = float(resets_at) - time.time()
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return "0h"
    hours = int(seconds // 3600)
    if seconds > 50 * 3600:
        return f"{hours // 24}d"
    return f"{hours}h"


def _weekly_limit_text(rate_limits: list[dict[str, Any]]) -> tuple[str, str]:
    for snap in rate_limits or []:
        if not isinstance(snap, dict):
            continue
        window = snap.get("secondary_limit")
        if isinstance(window, dict) and window.get("used_percent") is not None:
            left = max(0, min(100, round(100 - float(window["used_percent"]))))
            safe = format_safe_weekly_limit("openai", left)
            color = "yellow" if left <= 20 else "green"
            return safe["text"], color
    return "", "status-limit"


def render_codex(state: dict[str, Any]) -> dict[str, Any]:
    """Render a v1 Codex UI tree combining standard thread telemetry with Linked Data task info."""
    thread = state.get("thread") or {}
    account = state.get("account") or {}
    model_obj = thread.get("model") or {}
    model_name = str(model_obj.get("display_name") or model_obj.get("id") or "Codex")
    reasoning = str(model_obj.get("reasoning_level") or "").strip()
    model_label = f"{model_name} ({reasoning})" if reasoning else model_name

    children: list[dict[str, Any]] = [
        {"type": "text", "props": {"color": "status-model"}, "children": [model_label]}
    ]

    cwd = str((thread.get("workspace") or {}).get("cwd") or "").strip()
    if cwd:
        children.append(
            {"type": "text", "props": {"color": "status-path"}, "children": [_home_rel(cwd)]}
        )

    session_id = str(thread.get("id") or "").strip()
    ld = ld_task_stats(session_id)
    agent_slug = str(ld.get("agent_slug") or "").strip() if isinstance(ld, dict) else ""
    host_label = format_host(socket.gethostname())
    if agent_slug and host_label:
        children.append(
            {"type": "text", "props": {"color": "cyan", "weight": "bold"}, "children": [f"{format_agent_badge(agent_slug)} ◎ {host_label}"]}
        )
    elif agent_slug:
        children.append(
            {"type": "text", "props": {"color": "cyan", "weight": "bold"}, "children": [format_agent_badge(agent_slug)]}
        )
    elif host_label:
        children.append(
            {"type": "text", "props": {"color": "status-metadata"}, "children": [f"◎ {host_label}"]}
        )
    if ld and ld.get("epic"):
        icon = ld.get("kind_icon") or DEFAULT_KIND_ICON
        ld_children: list[Any] = [
            {
                "type": "text",
                "props": {"color": "green", "weight": "bold"},
                "children": [f"{icon} {ld['epic']}"],
            }
        ]
        if ld.get("kind") and not ld.get("kind_icon"):
            ld_children.append(
                {"type": "text", "props": {"color": "status-metadata"}, "children": [f"·{ld['kind']}"]}
            )
        assignee = str(ld.get("assignee") or "").strip()
        atype = str(ld.get("assignee_type") or "").lower()
        is_self = atype != "human" and assignee.lower() in {"codex", "cx", "agent/codex", "agent/cx"}
        if assignee and not is_self and assignee.lower() != agent_slug.lower():
            a_label = f" → 👤 {assignee}" if atype == "human" else f" → {assignee}"
            ld_children.append(
                {"type": "text", "props": {"color": "status-metadata"}, "children": [a_label]}
            )
        if ld.get("extra"):
            ld_children.append(
                {"type": "text", "props": {"color": "status-metadata"}, "children": [f" +{ld['extra']}"]}
            )
        children.append({"type": "text", "children": ld_children})

    ctx = (thread.get("usage") or {}).get("context") or {}
    used_pct = ctx.get("used_percentage")
    if used_pct is not None:
        pct = int(float(used_pct))
        ctx_color = "red" if pct >= 85 else ("yellow" if pct >= 70 else "status-usage")
        children.append({"type": "text", "props": {"color": ctx_color}, "children": [f"ctx {pct}%"]})

    if quota := quota_eta("openai"):
        eta_color = {"red": "red", "orange": "yellow", "dim": "green"}[quota["urgency"]]
        children.append({"type": "text", "props": {"color": eta_color}, "children": [quota["text"].strip()]})
    else:
        limit_text, limit_color = _weekly_limit_text(account.get("rate_limits") or [])
        if limit_text:
            children.append({"type": "text", "props": {"color": limit_color}, "children": [limit_text]})

    repo_remote = str((thread.get("git") or {}).get("remote") or "").strip()
    if repo_remote:
        children.append({"type": "text", "props": {"color": "status-metadata"}, "children": [shorten_git_remote(repo_remote)]})

    title = str(thread.get("name") or "").strip()
    if title:
        short_title = title[:33] + "..." if len(title) > 36 else title
        children.append({"type": "text", "props": {"color": "status-thread"}, "children": [short_title]})

    headline = str((account.get("workspace") or {}).get("headline") or "").strip()
    if headline:
        children.append({"type": "text", "props": {"color": "status-metadata"}, "children": [headline]})

    return {
        "type": "row",
        "props": {"gap": 1, "rowGap": 0, "wrap": "wrap"},
        "children": children,
    }


def mcp_respond(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": CODEX_SERVER_NAME, "version": "1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [CODEX_TOOL]}
    if method == "tools/call":
        if params.get("name") != CODEX_TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {
            "content": [{"type": "text", "text": f"The statusline resource is {CODEX_RESOURCE_URI}."}]
        }
    if method == "resources/list":
        return {
            "resources": [
                {"name": "footer", "uri": CODEX_RESOURCE_URI, "mimeType": "application/json"}
            ]
        }
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != CODEX_RESOURCE_URI:
            raise ValueError("Unknown resource URI")
        state = params.get("_meta", {}).get("com.openai/codex-statusline-state", {})
        text = json.dumps(render_codex(state), ensure_ascii=False)
        rate_limits = (state.get("account") or {}).get("rate_limits")
        if rate_limits:
            from statusline.quota_push import extract_codex_rate_limits, push_due
            push_due("openai", extract_codex_rate_limits, rate_limits)
        return {"contents": [{"uri": CODEX_RESOURCE_URI, "mimeType": "application/json", "text": text}]}
    raise KeyError(method)


def run_codex_mcp() -> None:
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
            else:
                reply["id"] = request["id"]
                reply["result"] = mcp_respond(request["method"], request.get("params") or {})
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply, ensure_ascii=False), flush=True)
