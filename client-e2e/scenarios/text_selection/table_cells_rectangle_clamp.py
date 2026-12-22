"""A cell rectangle dragged past the table's right and bottom edges stops at its last cells."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "Admiral\tNavy\tArlington\nMaintainer\tKernel\tPortland"

_PROMPT = "select several table cells"
_ANSWER = "\n".join([
    "| Name | Role | Team | City |",
    "| --- | --- | --- | --- |",
    "| Ada | Engineer | Core | Paris |",
    "| Grace | Admiral | Navy | Arlington |",
    "| Linus | Maintainer | Kernel | Portland |",
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    "\x1b[<0;26;16M\x1b[<32;119;26M\x1b[<0;119;26m",
]
