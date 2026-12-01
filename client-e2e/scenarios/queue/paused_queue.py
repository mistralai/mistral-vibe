"""A held queue says how to release it, and Enter releases it."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    queued_turn,
    turn_failed,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

request_methods = {"session/turn/queue/resume"}

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "second\r",
    turn_failed(),
    turn_queue_updated([queued_turn(2, "second")], paused=True),
    {"release": 2},
    "\r",
    take_snapshot(),
]
