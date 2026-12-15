"""An idle composer stays free of tips even after three completed replies."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {
    "VIBE_REPLAY_USER_HINT": "Press `←` on an empty prompt or run `/sessions` to browse and resume saved sessions."
}

screen_contains = ("Reply 3.",)
screen_excludes = ("Tip:",)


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
    *_turn("one", "Reply 1."),
    *_turn("two", "Reply 2."),
    *_turn("three", "Reply 3."),
]
