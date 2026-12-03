"""Down inside a recalled full last row moves the caret to the row after it instead of recalling the next entry."""

from __future__ import annotations

from e2e.app_server.config import COLUMNS
from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_FULL_ROW = "a" * (COLUMNS - 3)
_UP = "\x1b[A"
_DOWN = "\x1b[B"
_LEFT = "\x1b[D"

timeline: Timeline = [
    _FULL_ROW + "\r",
    turn_started(),
    user_msg(_FULL_ROW),
    assistant_msg("first"),
    turn_completed(),
    "newer\r",
    turn_started(),
    user_msg("newer"),
    assistant_msg("second"),
    turn_completed(),
    _UP,
    _UP,
    _LEFT,
    _DOWN,
    "b",
]

screen_rows = {35: "> " + _FULL_ROW, 36: "  b"}
screen_cursor = (36, 3)
