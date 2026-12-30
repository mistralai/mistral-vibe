"""A workspace read keeps the server's reason and its available choices."""

from __future__ import annotations

from e2e.app_server.events import tool_approval, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}
timeline: Timeline = [
    "inspect the log\r",
    turn_started(),
    user_msg("inspect the log"),
    tool_approval(
        "read_file",
        "file_read",
        {"filePath": "build.log", "offset": -1, "limit": None},
        reason="Read the final build status.",
    ),
]
screen_contains = (
    "Allow Vibe to read this file?",
    "build.log",
    "Read the last line",
    "Read the final build status.",
    "Allow for remainder of this session",
)
screen_excludes = ("outside this workspace", "offset:")
