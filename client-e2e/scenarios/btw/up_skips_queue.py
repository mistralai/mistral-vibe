"""Up in the /btw box never selects a queued prompt, so Enter asks what was typed."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_UP = "\x1b[A"

handshake = {"session/sideQuestion": {"answer": "Renaming the parser."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "queued prompt\r",
    "/btw\r",
    _UP,
    "why?\r",
]

screen_contains = ("> why?", "Renaming the parser.")
