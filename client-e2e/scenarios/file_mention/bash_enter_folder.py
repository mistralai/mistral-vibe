"""In `!` mode, Enter on a typed folder runs the command with its raw path, without `@`."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline

_COMMAND = "ls at_popup/"

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {"session/shellCommand": [manual_shell(_COMMAND, entry_id="$operationId")]}

timeline: Timeline = ["!ls @at_popup/", "\r"]

screen_contains = (_COMMAND,)
