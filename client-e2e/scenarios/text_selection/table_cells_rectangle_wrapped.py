"""Wrapped cells in a cell rectangle are each copied on one line."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = (
    "Long table cell text wraps instead of disappearing beyond the viewport\t"
    "Neighboring content must stay outside the selection\n"
    "Every selected cell is copied on one line\tTabs separate the cells"
)

_PROMPT = "select several table cells"
_ANSWER = "\n".join([
    "| Feature | Behavior | Notes |",
    "| --- | --- | --- |",
    (
        "| Table cells | Long table cell text wraps instead of disappearing beyond "
        "the viewport | Neighboring content must stay outside the selection |"
    ),
    "| Copy | Every selected cell is copied on one line | Tabs separate the cells |",
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    "\x1b[<0;19;15M\x1b[<32;70;17M\x1b[<0;70;17m",
]
