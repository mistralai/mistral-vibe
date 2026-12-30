"""Collapsing restores the command even when a description and glob need scrolling."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline, resize

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}
timeline: Timeline = [
    "list files\r",
    turn_started(),
    user_msg("list files"),
    tool_approval(
        "bash",
        "shell",
        {"command": "ls /tmp/photos/*.png", "description": "List images"},
        required_permissions=[
            {"scope": "outside_directory", "invocationPattern": f"/tmp/photos/{i}.png"}
            for i in ["*", 0, 1, 2, 3]
        ],
    ),
    {"release": 4},
    resize(16, 50),
    "p",
    "\x1b[6~",
    "p",
]
screen_contains = (
    "ls /tmp/photos/*.png",
    "List images",
    "Run this command? Review permissions ↓",
    "p show paths",
    "4. Deny",
)
