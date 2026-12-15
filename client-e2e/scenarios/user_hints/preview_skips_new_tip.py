"""An open code preview takes priority over the next eligible working tip."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, resize, take_snapshot

env = {"VIBE_REPLAY_USER_HINT": "random"}
screen_contains = ("Fourth turn", "? Tip:")


def _long_turn() -> Timeline:
    return [
        "hi\r",
        turn_started(),
        user_msg("hi"),
        turn_completed(),
        {"release": 3},
        advance(30_000),
        {"release": 1},
    ]


timeline: Timeline = [
    *_long_turn(),
    *_long_turn(),
    resize(55, 120),
    "Where is the entry point?\r",
    turn_started(),
    user_msg("Where is the entry point?"),
    assistant_msg(
        "See [greet.py:12](code_preview/greet.py:12) for the entry point.",
        generation_status="in_progress",
    ),
    turn_completed(),
    {"release": 4},
    "\x1b[<35;7;19M",
    advance(300),
    advance(29_700),
    take_snapshot("preview_at_deadline"),
    {"release": 1},
    "Fourth turn\r",
    turn_started(),
    user_msg("Fourth turn"),
    {"release": 3},
    advance(30_000),
]
