"""A long requested path scrolls without displacing the resolved target."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline, resize

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0", "VIBE_INPUT_GRACE_PERIOD_MS": "0"}
_request = tool_approval(
    "read_file", "file_read", {"filePath": "folder/" * 104 + "link", "limit": 1}
)
_request["params"]["callback"]["detail"].update(
    outsideDefaultScope=True, resolvedPath="/other/photo.png"
)
timeline: Timeline = [
    "inspect photo\r",
    turn_started(),
    user_msg("inspect photo"),
    _request,
    {"release": 4},
    resize(24, 80),
    "\x1b[6~" * 3,
]
screen_contains = (
    "Resolved path: /other/photo.png",
    "folder/link",
    "Read the first line of text, or the full image",
    "Allow once",
)
