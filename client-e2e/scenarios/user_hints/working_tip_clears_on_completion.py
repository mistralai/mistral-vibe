"""A working tip disappears when the turn finishes, without any input."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."

env = {"VIBE_REPLAY_USER_HINT": _TIP}

screen_contains = ("Done.",)
screen_excludes = ("Tip:",)

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg("Done."),
    turn_completed(),
    {"release": 3},
    advance(30000),
    take_snapshot("during_turn"),
    {"release": 2},
]
