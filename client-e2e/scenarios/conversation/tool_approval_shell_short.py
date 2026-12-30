"""A wrapped path toggle never displaces the command on a short terminal."""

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
        {"command": "ls /tmp/photos/*.png"},
        required_permissions=[
            {"scope": "outside_directory", "invocationPattern": f"/tmp/photos/{i}.png"}
            for i in range(4)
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
    "Outside workspace: /tmp/photos (4 image paths)",
    "p show paths",
    "4. Deny",
)
