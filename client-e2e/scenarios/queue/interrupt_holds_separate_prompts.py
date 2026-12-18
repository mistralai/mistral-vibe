"""Esc holds the prompts queued behind the turn as separate items; Enter runs each as its own turn."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    queued_turn,
    turn_completed,
    turn_interrupted,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

request_methods = {"session/turn/queue/resume"}

screen_contains = ("Second done.", "Third done.")
screen_excludes = ("Queued",)

# The server ends the turn and holds both queued prompts, each its own item.
on_request = {
    "turn/interrupt": [
        turn_interrupted(),
        turn_queue_updated(
            [queued_turn(2, "second"), queued_turn(3, "third")], paused=True
        ),
    ]
}

# Each queued prompt's turn waits until Enter resumes the queue: start, the
# queue left behind it (the harness drain for the last one), the user echo,
# the reply, and completion.
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "second\r",
    turn_started(),
    turn_queue_updated([queued_turn(3, "third")]),
    user_msg("second"),
    assistant_msg("Second done."),
    turn_completed(),
    "third\r",
    turn_started(),
    user_msg("third"),
    assistant_msg("Third done."),
    turn_completed(),
    "\x1b",
    take_snapshot("held"),
    "\r",
    {"release": 10},
    take_snapshot(),
]
