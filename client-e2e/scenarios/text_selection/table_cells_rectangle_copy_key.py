"""With autocopy off, the copy key copies a table cell rectangle as TSV and tags the copy as `table_cells`."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

request_methods = {"telemetry/record"}
env = {"SSH_TTY": "/dev/pts/0"}
handshake = {
    "config/read": {"config": {"autocopyToClipboard": False}},
    "runtime/read": {"runtime": {"config": {"autocopyToClipboard": False}}},
}
expected_clipboard = "Engineer\tCore\tParis\nAdmiral\tNavy\tArlington"

_PROMPT = "copy several table cells"
_ANSWER = "\n".join([
    "| Name | Role | Team | City |",
    "| --- | --- | --- | --- |",
    "| Ada | Engineer | Core | Paris |",
    "| Grace | Admiral | Navy | Arlington |",
    "| Linus | Maintainer | Kernel | Portland |",
])
_COPY = "\x1b[99;9u"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    "\x1b[<0;26;14M\x1b[<32;86;16M\x1b[<0;86;16m",
    _COPY,
]
