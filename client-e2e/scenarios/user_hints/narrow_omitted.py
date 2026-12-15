"""A working tip that cannot fit at the deadline does not appear on a later resize."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, resize

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."

env = {"VIBE_REPLAY_USER_HINT": _TIP}

screen_contains = ("Generating…",)
screen_excludes = ("Tip:",)

timeline: Timeline = [
    resize(10, 60),
    "hi\r",
    turn_started(),
    user_msg("hi"),
    {"release": 3},
    advance(30000),
    resize(24, 80),
]
