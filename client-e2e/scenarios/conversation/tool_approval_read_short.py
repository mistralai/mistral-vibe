"""An external read cannot be approved with no room to review its details."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline, resize

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}
_request = tool_approval(
    "read_file",
    "file_read",
    {"filePath": "/other/log", "limit": 150},
    reason="Inspect the log.",
)
_request["params"]["callback"]["detail"].update(
    outsideDefaultScope=True, resolvedPath="/other/log"
)
timeline: Timeline = [
    "inspect log\r",
    turn_started(),
    user_msg("inspect log"),
    _request,
    {"release": 4},
    resize(13, 80),
]
screen_contains = ("enlarge terminal", "Deny")
screen_excludes = ("Allow once",)
