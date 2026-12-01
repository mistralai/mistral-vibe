"""While /retry runs ahead of a held queue, the header keeps its keys and Enter releases the queue."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    discard_entry,
    queued_turn,
    turn_interrupted,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

held = [queued_turn(2, "second")]
on_request = {
    "turn/interrupt": [
        discard_entry("partial", cause="interrupt"),
        turn_interrupted(),
        turn_queue_updated(held, paused=True),
    ]
}

request_methods = {"session/turn/queue/resume"}
screen_contains = ("Retrying", "second")

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Let me che", entry_id="partial", generation_status="in_progress"),
    {"release": 4},
    "second\r",
    "\x1b",
    "/retry\r",
    take_snapshot("retrying"),
    "\r",
]
