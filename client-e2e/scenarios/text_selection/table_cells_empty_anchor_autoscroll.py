"""A drag held at the bottom edge from an empty table cell auto-scrolls and grows into a cell rectangle."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_EMPTY_ROW = 11


def _note(index: int) -> str:
    return "" if index == _EMPTY_ROW else f"Note {index:02d}"


env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "\n".join(_note(index) for index in range(_EMPTY_ROW, 31))

_PROMPT = "auto-scroll from an empty cell"
_TABLE = "\n".join([
    "| Name | Value | Notes |",
    "| --- | --- | --- |",
    *(
        f"| Row {index:02d} | Value {index:02d} | {_note(index)} |"
        for index in range(1, 31)
    ),
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_TABLE),
    turn_completed(),
    "\x1b[1;2A" * 40,
    "\x1b[<0;85;34M",
    "\x1b[<32;86;34M",
    "\x1b[<0;86;34m",
]
