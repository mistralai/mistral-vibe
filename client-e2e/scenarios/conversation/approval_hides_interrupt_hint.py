"""While a turn waits on a tool approval, Esc and Ctrl+C deny it, so the loading line offers no interrupt."""

from __future__ import annotations

from e2e.app_server.events import (
    tool_approval,
    tool_approval_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0", "VIBE_INPUT_GRACE_PERIOD_MS": "0"}

_PROMPT = "clean the build"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    tool_approval_added("bash", "shell", {"command": "rm -rf build"}),
    tool_approval("bash", "shell", {"command": "rm -rf build"}),
    {"release": 5},
]

screen_contains = ("rm -rf build", "↑↓/jk navigate")
screen_excludes = ("to interrupt",)
