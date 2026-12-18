"""A prompt the server drops from the queue outside this client's view leaves it too."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

screen_excludes = ("second",)

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "second\r",
    turn_queue_updated(),
    {"release": 1},
]
