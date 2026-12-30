"""Approval stays disabled until the warning, command and wrapped hints all fit."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline, resize, take_snapshot

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0", "VIBE_INPUT_GRACE_PERIOD_MS": "0"}
request_methods = {"callback/result"}
timeline: Timeline = [
    "list files\r",
    turn_started(),
    user_msg("list files"),
    tool_approval(
        "bash",
        "shell",
        {"command": "ls /tmp/photos/*.png"},
        required_permissions=[
            {"scope": "outside_directory", "invocationPattern": f"/tmp/photos/{i}.png"}
            for i in range(4)
        ],
    ),
    {"release": 4},
    resize(9, 50),
    "y",
    "p",
    resize(16, 48),
    "\x1b[6~",
    "p",
    resize(12, 50),
    "y",
    "p",
    take_snapshot("blocked"),
    resize(15, 35),
    "p",
    take_snapshot("review"),
]
screen_contains = (
    "Review permissions ↓",
    "ls /tmp/photos/*.png",
    "p show paths",
    "4. Deny",
)
