"""A working tip too wide for a narrow terminal stays on one row, cut with an ellipsis, one blank row under the queued prompt."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    queued_turn,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, advance, resize, take_snapshot

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."

env = {"VIBE_REPLAY_USER_HINT": _TIP}
handshake = {"session/start": {"state": {"session": {"harness": "unified"}}}}

screen_contains = (
    "Working on it.",
    "second",
    "? Tip: Run /branch to fork this conversation into a new…",
)
screen_excludes = ("without changing",)

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it.", generation_status="in_progress"),
    turn_queue_updated([queued_turn(2, "second")]),
    {"release": 5},
    advance(30000),
    resize(40, 60),
    take_snapshot("cut_with_queue"),
]
