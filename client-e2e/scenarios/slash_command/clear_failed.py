"""A `/clear` the server rejects reads back the conversation the session still holds."""

from __future__ import annotations

import json

from e2e.app_server.events import (
    SESSION_ID,
    assistant_msg,
    cleared_state,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_first_turn = [
    turn_started(),
    user_msg("hi"),
    assistant_msg("Hi. What do you need?"),
    turn_completed(),
]

# The kept session, as the read after the refused clear answers it.
_kept = json.loads(json.dumps(cleared_state()))
_kept["session"]["id"] = SESSION_ID
_kept["eventId"] = len(_first_turn) + 1
_kept["history"] = [
    event["params"]["entry"]
    for event in _first_turn
    if event["method"] == "history/entryAdded"
]

request_methods = {"session/history/clear", "session/read"}

handshake = {
    "session/history/clear": {
        "error": {"code": "internal_error", "message": "Session store unavailable"}
    },
    "session/read": {"lastEventId": _kept["eventId"], "state": _kept},
}

timeline: Timeline = ["hi\r", *_first_turn, "/clear\r"]

screen_contains = (
    "Failed to clear history: Session store unavailable",
    "Hi. What do you need?",
)
screen_excludes = ("New conversation started.",)
