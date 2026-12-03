"""/model opens while a turn runs; the pick is saved and applies when the turn ends."""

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
    "/model\r",
    "\x1b[B",
    "\r",
    "\r",
]

screen_contains = ("Working on it.", "Saved; it applies when the current turn ends.")
screen_excludes = ("Slash commands cannot be queued", "Failed to apply", "Applied:")
