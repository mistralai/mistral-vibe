"""A completion tip stays on the loading row, left of a rail chip, instead of adding a row above it."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    todo,
    todo_item,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_REPLAY_USER_HINT": "sequence"}

screen_contains = ("≡ 0/1",)


def _turn(prompt: str, reply: str) -> Timeline:
    return [
        f"{prompt}\r",
        turn_started(),
        user_msg(prompt),
        assistant_msg(reply),
        turn_completed(),
        {"release": 5},
    ]


timeline: Timeline = [
    "one\r",
    turn_started(),
    user_msg("one"),
    todo([todo_item("t1", "Ship hints", "in_progress")]),
    assistant_msg("Reply 1."),
    turn_completed(),
    {"release": 6},
    *_turn("two", "Reply 2."),
    *_turn("three", "Reply 3."),
    take_snapshot("completion_tip_beside_rail"),
]
