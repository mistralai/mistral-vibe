"""Dragging from a wrapped table cell onto its right border stays inside that logical cell."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "ong table cell text wraps instead of"

_PROMPT = "select within a table cell"
_ANSWER = "\n".join([
    "| Feature | Behavior | Notes |",
    "| --- | --- | --- |",
    (
        "| Table cells | Long table cell text wraps instead of disappearing beyond "
        "the viewport | Neighboring content must stay outside the selection |"
    ),
])
_DRAG = "\x1b[<0;20;14M\x1b[<32;64;14M\x1b[<0;64;14m"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _DRAG,
]
