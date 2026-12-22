"""Dragging a tool approval detail pane's scrollbar scrolls the detail."""

from __future__ import annotations

from e2e.app_server.events import (
    tool_approval,
    tool_approval_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}

_COMMAND = {"command": "\n".join(f"echo line-{i:02}" for i in range(1, 61))}

_PRESS = "\x1b[<0;118;16M"
_DRAG = "\x1b[<32;118;38M"
_RELEASE = "\x1b[<0;118;38m"

timeline: Timeline = [
    "run the command\r",
    turn_started(),
    user_msg("run the command"),
    tool_approval_added("bash", "shell", _COMMAND),
    tool_approval("bash", "shell", _COMMAND),
    {"release": 5},
    _PRESS,
    _DRAG,
    _RELEASE,
]
screen_contains = ("echo line-60",)
screen_excludes = ("echo line-05",)
