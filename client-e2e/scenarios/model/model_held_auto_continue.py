"""A turn that ends on a truncated stream and auto-continues applies the held pick: its notice leaves."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    discard_entry,
    turn_failed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

handshake = {"config/model/write": {"status": "pending"}}
# The continued turn's events ride its turn/start, as the replay's answer to it; it is still running.
on_request = {
    "turn/start": [
        turn_started(),
        assistant_msg("Continued on the new model.", generation_status="in_progress"),
    ]
}

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg("partial", entry_id="partial", generation_status="in_progress"),
    discard_entry("partial"),
    turn_failed(code="incomplete_stream", message="Stream ended early"),
    {"release": 4},
    "/model\r",
    "\x1b[B",
    "\r",
    "\r",
    {"release": 2},
]

screen_contains = ("Continued on the new model.",)
screen_excludes = (
    "Saved; it applies when the current turn ends.",
    "Stream ended early",
)
