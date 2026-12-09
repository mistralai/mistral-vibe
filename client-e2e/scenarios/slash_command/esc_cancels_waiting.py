"""Esc during a turn cancels the waiting slash command first and leaves the turn running."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

handshake = {"workspace/prompt/prepare": {"prompt": {"promptText": None}}}
screen_contains = ("Working on it.",)
screen_excludes = ("» Waiting", "Interrupted", "─ Settings ─")

timeline: Timeline = [
    "long task\r",
    turn_started(),
    user_msg("long task"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    "/config\r",
    "\x1b",
    {"release": 1},
]
