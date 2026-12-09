"""A working tip appears under the transcript, marked with `?`, once a turn has run for 30 seconds."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."

env = {"VIBE_REPLAY_USER_HINT": _TIP}

screen_contains = (
    "Generating…",
    "? Tip: Run /branch to fork this conversation into a new session without changing this one.",
)

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    {"release": 3},
    advance(30000),
    take_snapshot("working_tip"),
]
