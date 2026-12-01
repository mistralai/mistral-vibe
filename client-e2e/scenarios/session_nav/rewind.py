"""`r` on a prompt opens rewind on that prompt, as `/rewind` would."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_CTRL_X = "\x18"
_UP = "\x1b[A"

request_methods = {"session/rewind/read"}
timeline: Timeline = [
    "fix it\r",
    turn_started(),
    user_msg("fix it"),
    assistant_msg("Fixed."),
    turn_completed(),
    _CTRL_X,
    _UP,
    "r",
]
