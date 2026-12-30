"""The last path remains reachable after expanding below a long command."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0", "VIBE_INPUT_GRACE_PERIOD_MS": "0"}
timeline: Timeline = [
    "list files\r",
    turn_started(),
    user_msg("list files"),
    tool_approval(
        "bash",
        "shell",
        {"command": "echo start\n" + "echo next\n" * 40 + "ls /tmp/photos/*.png"},
        required_permissions=[
            {
                "scope": "outside_directory",
                "invocationPattern": f"/tmp/photos/{i:02}.png",
            }
            for i in range(76)
        ],
    ),
    {"release": 4},
    "\x1b[6~" * 4,
    "p",
    "\x1b[6~" * 5,
]
screen_contains = (
    "Run this command? Review permissions ↓",
    "/tmp/photos/75.png",
    "p hide paths",
)
screen_excludes = ("echo start",)
