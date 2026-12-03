"""When the terminal is too narrow, a working tip is omitted instead of being clipped."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, resize

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."

env = {"VIBE_REPLAY_USER_HINT": _TIP}

screen_contains = ("Generating…",)
screen_excludes = ("Tip:",)

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    {"release": 3},
    advance(30000),
    resize(24, 28),
]
