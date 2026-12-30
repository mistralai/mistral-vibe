"""An external read shows its target once and summarizes the requested lines."""

from __future__ import annotations

from e2e.app_server.events import (
    tool_approval,
    tool_approval_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}

_PATH = "/projects/other-worktree/vibe/cli-rust/src/server/proto_mcp.rs"
_ARGS = {"filePath": _PATH, "limit": 150}
_TOOL = "file_system.read_file"
_REQUEST = tool_approval(_TOOL, "file_read", _ARGS)
_ADDED = tool_approval_added(_TOOL, "file_read", _ARGS)
for entry in (_ADDED["params"]["entry"], _REQUEST["params"]["callback"]):
    entry["detail"]["effect"]["display"]["statusText"] = "Reading file"
    entry["detail"].update(
        outsideDefaultScope=True,
        resolvedPath=_PATH,
        choices=["approve", "deny", "cancel_turn"],
        requiredPermissions=[{"label": f"outside workdir ({_PATH})"}],
        reason="The agent requested permission to run this tool.",
    )

timeline: Timeline = [
    "inspect the protocol\r",
    turn_started(),
    user_msg("inspect the protocol"),
    _ADDED,
    _REQUEST,
    take_snapshot(),
]

screen_contains = (
    "Allow Vibe to read a file outside this workspace?",
    _PATH,
    "Read the first 150 lines",
    "1. Allow once",
    "2. Deny",
)
screen_excludes = (
    "outside workdir",
    "file_path:",
    "limit:",
    "The agent requested",
    _TOOL,
)
