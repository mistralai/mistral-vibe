"""Prompts queued during a turn are promoted one by one, each as its own turn."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    queued_turn,
    turn_completed,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

# The first turn holds its completion until all three prompts are queued; each
# queued turn then releases five events: start, the queue still held behind it
# (the harness drain for the last one), the user echo, the reply, and completion.
timeline: Timeline = [
    "sleep for 10 s\r",
    turn_started(),
    user_msg("sleep for 10 s"),
    turn_completed(),
    {"release": 3},
    "message 1\r",
    turn_started(),
    turn_queue_updated([queued_turn(3, "message 22"), queued_turn(4, "message 3")]),
    user_msg("message 1"),
    assistant_msg("Received message 1."),
    turn_completed(),
    "message 22\r",
    turn_started(),
    turn_queue_updated([queued_turn(4, "message 3")]),
    user_msg("message 22"),
    assistant_msg("Received message 22."),
    turn_completed(),
    "message 3\r",
    turn_started(),
    user_msg("message 3"),
    assistant_msg("Received message 3."),
    turn_completed(),
    take_snapshot("queued"),
    {"release": 16},
    take_snapshot(),
]
