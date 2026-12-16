"""Tool breakdown: icons, merging, and unbounded names."""

import re
from collections import Counter

from statusline.status_line import _ftop_tools, _tool_icon


def _plain(s):
    return re.sub(r"\x1b\[[0-9;]*m", "", s)


def test_mcp_names_do_not_reach_the_line():
    assert _tool_icon("mcp__plugin_openviking-memory_openviking__health") == "🔌"
    assert _tool_icon("Bash") == "❯"
    assert _tool_icon("SomeNewTool") == "SomeNewTool"


def test_shared_icons_merge_into_one_entry():
    tools = Counter({
        "Bash": 100, "PowerShell": 8,
        "mcp__a__one": 3, "mcp__b__two": 2,
        "Read": 5,
    })
    assert _plain(_ftop_tools(tools)) == "❯ 108 🔌 5 📖 5"


def test_supported_claude_tools_have_icons():
    names = {
        "Agent", "Artifact", "ArtifactCheck", "ArtifactComments", "ArtifactData",
        "AskUserQuestion", "Bash", "BashOutput", "Brief", "Computer", "Config",
        "CronCreate", "CronDelete", "CronList", "Edit",
        "EnterPlanMode", "EnterWorktree", "ExitPlanMode", "ExitWorktree",
        "Glob", "Grep", "KillShell", "LS", "LSP",
        "ListAgents", "ListMcpResources", "ListMcpResourcesTool", "Monitor",
        "MultiEdit", "NotebookEdit", "NotebookRead", "PowerShell",
        "PushNotification", "Read", "ReadMcpResource", "ReadMcpResourceDirTool",
        "ReadMcpResourceTool", "ReadNotifications", "RemoteTrigger",
        "ScheduleWakeup", "SendFeedback", "SendMessage", "SendUserFile",
        "SendUserMessage", "SetGoal", "Skill", "Sleep", "StructuredOutput",
        "SubagentHandback", "TaskCreate", "TaskGet", "TaskList", "TaskOutput",
        "TaskStop", "TaskUpdate", "TeamCreate", "TeamDelete", "TodoRead",
        "TodoWrite", "ToolSearch", "WebFetch", "WebSearch", "Workflow", "Write",
        "advisor", "code_execution", "web_fetch", "web_search",
    }
    assert [name for name in sorted(names) if _tool_icon(name) == name] == []


def test_artifact_variants_merge_and_advisor_has_icon():
    tools = Counter({
        "Artifact": 2, "ArtifactData": 4, "ArtifactCheck": 1, "ArtifactComments": 3,
        "advisor": 5, "SubagentHandback": 2, "ReadNotifications": 3,
    })
    assert _plain(_ftop_tools(tools)) == "📦 10 🦉 5 📬 3 🤝 2"


def test_unknown_tool_name_remains_visible():
    assert _tool_icon("Grag") == "Grag"


def test_worktree_uses_the_session_fork_icon():
    assert _tool_icon("EnterWorktree") == "⑂"
