"""The loader keeps running from a turn's end until the server starts the queued prompt."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

screen_contains = ("Generating…", "Esc to interrupt")

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "second\r",
    turn_completed(),
    {"release": 1},
]
