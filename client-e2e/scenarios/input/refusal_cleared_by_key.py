"""A refusal notice above the input stays until the next key, which clears it."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    queued_turn,
    turn_interrupted,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

settle_per_key = True
screen_contains = ("! echo heldx",)
screen_excludes = ("Shell commands cannot be queued",)
on_request = {
    "turn/interrupt": [
        turn_interrupted(),
        turn_queue_updated([queued_turn(2, "next")], paused=True),
    ]
}
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "next\r",
    "\x1b",
    "!echo held",
    "\r",
    "x",
]
