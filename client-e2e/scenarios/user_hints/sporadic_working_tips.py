"""Some long turns skip the tip, and cooldown blocks the next winning roll."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

env = {"VIBE_REPLAY_USER_HINT": "random"}
screen_contains = ("Generating…", "Fifth prompt")
screen_excludes = ("Tip:",)


def _long_turn(prompt: str, label: str | None = None) -> Timeline:
    steps: Timeline = [
        f"{prompt}\r",
        turn_started(),
        user_msg(prompt),
        assistant_msg("Done."),
        turn_completed(),
        {"release": 3},
        advance(30_000),
    ]
    if label:
        steps.append(take_snapshot(label))
    steps.append({"release": 2})
    return steps


timeline: Timeline = [
    *_long_turn("First prompt", "first_turn"),
    *_long_turn("Second prompt"),
    *_long_turn("Third prompt", "third_turn"),
    *_long_turn("Fourth prompt"),
    "Fifth prompt\r",
    turn_started(),
    user_msg("Fifth prompt"),
    {"release": 3},
    advance(30_000),
]
