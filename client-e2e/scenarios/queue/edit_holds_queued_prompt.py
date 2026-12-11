"""Editing a queued prompt holds it on the server until saved or cancelled."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_UP = "\x1b[A"
_ESC = "\x1b"

screen_contains = ("second edited",)

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    "second\r",
    _UP,
    "\r",
    _ESC,
    "\r",
    {"release": 1},
    " edited\r",
]
