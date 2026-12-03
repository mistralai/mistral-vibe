"""A pick saved while a turn runs is noted on the loading row, not the transcript, and the note leaves when the turn ends."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_delta,
    assistant_msg,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_HELD = "Saved; it applies when the current turn ends."
_ASSISTANT_ID = "streaming-assistant"

handshake = {"config/model/write": {"status": "pending"}}

# The first release is the three events below plus the queue update the harness adds after `turn/started`.
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg(
        "Working on it.", entry_id=_ASSISTANT_ID, generation_status="in_progress"
    ),
    assistant_delta(_ASSISTANT_ID, "\n\nStill streaming after the pick."),
    turn_completed(),
    {"release": 4},
    "/model\r",
    "\x1b[B",
    "\r",
    "\r",
    {"release": 1},
    {"release": 1},
]

screen_contains = ("Still streaming after the pick.",)
screen_excludes = (_HELD, "Failed to apply")
