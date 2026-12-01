"""A slash command refused during a turn leaves the input and its cursor untouched."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline

screen_contains = ("/ mcxp",)
screen_excludes = ("/ xmcp",)
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "/mcp",
    "\x1b[D",
    "\r",
    "x",
]
