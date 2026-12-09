"""Scrolling up a long reply carries the working tip down out of view with it, instead of pinning it at the bottom."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_WHEEL_UP = "\x1b[<64;60;20M"
_REPLY = "\n\n".join(f"Streamed reply line {n:02d}." for n in range(1, 31))

env = {"VIBE_REPLAY_USER_HINT": _TIP}

screen_contains = ("Streamed reply line 30.", "Jump to bottom")
screen_excludes = ("Tip:",)

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg(_REPLY, generation_status="in_progress"),
    {"release": 4},
    advance(30000),
    take_snapshot("at_bottom"),
    _WHEEL_UP,
    take_snapshot("scrolled_up"),
]
