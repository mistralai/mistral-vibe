"""A cell rectangle that starts in the header row copies the header cells too."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "Role\tTeam\nEngineer\tCore"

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
    "\x1b[<0;26;12M\x1b[<32;62;14M\x1b[<0;62;14m",
]
