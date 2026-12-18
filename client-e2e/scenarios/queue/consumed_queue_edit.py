"""A consumed queued edit is copied as a new prompt without replacing its neighbour."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    queued_turn,
    turn_completed,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_UP = "\x1b[A"

screen_contains = ("third", "second edited")

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    "second\r",
    turn_started(),
    # The third prompt, sent on its own, stays queued behind the started one.
    turn_queue_updated([queued_turn(3, "third")]),
    user_msg("second"),
    assistant_msg("Processing second."),
    "third\r",
    _UP,
    _UP,
    "\r",
    " edited",
    {"release": 1},
    {"release": 2},
    "\r",
    "\r",
    {"release": 2},
]
