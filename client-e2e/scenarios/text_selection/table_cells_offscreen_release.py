"""Releasing a cell rectangle whose table was wheeled off screen still copies every selected row."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "\n".join(
    f"Row {index:02d}\tValue {index:02d}" for index in range(1, 4)
)
screen_rows = {2: "  Later paragraph 09."}

_PROMPT = "scroll a table selection away"
_TABLE = "\n".join([
    "| Name | Value | Notes |",
    "| --- | --- | --- |",
    *(
        f"| Row {index:02d} | Value {index:02d} | Note {index:02d} |"
        for index in range(1, 7)
    ),
])
_LATER = "\n\n".join(f"Later paragraph {index:02d}." for index in range(1, 41))

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_TABLE),
    assistant_msg(_LATER),
    turn_completed(),
    "\x1b[1;2A" * 60,
    "\x1b[<0;6;14M",
    "\x1b[<32;39;18M",
    "\x1b[<65;39;18M" * 20,
    "\x1b[<0;39;18m",
]
