"""A saved model with a session-only level whose level is refused: the model still parks, and only the level fails."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_REASON = "This configuration fixes the thinking level"

# The saved model write parks; the session-only level write is refused.
handshake = {
    "config/model/write": [
        {"status": "pending"},
        {"error": {"code": "invalid_params", "message": _REASON}},
    ]
}

timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    {"release": 4},
    "/model\r",
    "\x1b[B",
    "\r",
    "s",
]

screen_contains = (f"Failed to apply: thinking medium — {_REASON}",)
screen_excludes = ("Failed to apply: model",)
