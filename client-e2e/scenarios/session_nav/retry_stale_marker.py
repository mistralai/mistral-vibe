"""An older interrupt marker, whose /retry offer a later prompt ended, neither offers nor runs a retry."""

from __future__ import annotations

from e2e.app_server.events import turn_interrupted, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_CTRL_X = "\x18"
_UP = "\x1b[A"

on_request = {"turn/interrupt": [turn_interrupted()]}

screen_contains = ("Esc leave",)
screen_excludes = ("Enter retry", "r rewind")

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first", entry_id="first"),
    {"release": 2},
    "\x1b",
    "second\r",
    turn_started(),
    user_msg("second", entry_id="second"),
    {"release": 2},
    "\x1b",
    _CTRL_X,
    _UP,
    _UP,
    "\r",
]
