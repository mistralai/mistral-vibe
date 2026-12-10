"""In `!` mode, Enter after the arrows picked a file takes its raw path, without `@`."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline

_COMMAND = "cat at_popup/alpha.md"

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {"session/shellCommand": [manual_shell(_COMMAND, entry_id="$operationId")]}

timeline: Timeline = ["!cat @at_popup/", "\x1b[B", "\r", "\r"]

screen_contains = (_COMMAND,)
