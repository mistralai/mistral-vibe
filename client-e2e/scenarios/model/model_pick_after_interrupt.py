"""A pick right after Esc, before the interrupted turn's turn/completed, is held by the server: never reported as applied."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline

handshake = {"config/model/write": {"status": "pending"}}

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "\x1b",
    "/model\r",
    "\x1b[B",
    "\r",
    "\r",
]

screen_contains = ("Saved; it applies when the current turn ends.",)
screen_excludes = ("Applied:", "Failed to apply")
