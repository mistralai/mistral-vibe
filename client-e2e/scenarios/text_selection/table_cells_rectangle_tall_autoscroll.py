"""A cell rectangle auto-scrolled down a tall table keeps every row after its anchor cell leaves the screen."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "\n".join(
    f"Row {index:02d}\tValue {index:02d}" for index in range(1, 31)
)
screen_rows = {
    32: (
        "  │ Row 30                          │ Value 30"
        "                                │ Note 30                              │"
    )
}

_PROMPT = "select down a tall table"
_TABLE = "\n".join([
    "| Name | Value | Notes |",
    "| --- | --- | --- |",
    *(
        f"| Row {index:02d} | Value {index:02d} | Note {index:02d} |"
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
    "\x1b[<0;6;14M",
    "\x1b[<32;50;38M",
    "\x1b[<0;50;38m",
]
