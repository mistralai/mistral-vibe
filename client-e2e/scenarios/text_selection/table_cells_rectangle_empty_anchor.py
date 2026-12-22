"""A drag that starts in an empty table cell still copies the rectangle of whole cells as TSV."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "\tCore\tParis\nAdmiral\tNavy\tArlington"

_PROMPT = "select several table cells"
_ANSWER = "\n".join([
    "| Name | Role | Team | City |",
    "| --- | --- | --- | --- |",
    "| Ada |  | Core | Paris |",
    "| Grace | Admiral | Navy | Arlington |",
    "| Linus | Maintainer | Kernel | Portland |",
])

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    "\x1b[<0;26;14M\x1b[<32;86;16M\x1b[<0;86;16m",
    take_snapshot(),
]
