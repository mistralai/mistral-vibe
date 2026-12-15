"""A blank row separates a full transcript from the Generating row above the prompt box."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

_REPLY = "\n\n".join(f"The story goes on with line {i:02d}." for i in range(1, 24))

timeline: Timeline = [
    "tell me a story\r",
    turn_started(),
    user_msg("tell me a story"),
    assistant_msg(_REPLY, generation_status="in_progress"),
    take_snapshot(),
]

screen_rows = {34: ""}
screen_contains = ("Generating",)
