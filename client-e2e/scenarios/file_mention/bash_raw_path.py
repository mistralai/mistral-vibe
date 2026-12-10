"""In `!` mode, Tab on a file inserts its raw path, without `@`, into the shell command."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline

_COMMAND = "cat at_popup/beta.md"

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {"session/shellCommand": [manual_shell(_COMMAND, entry_id="$operationId")]}

timeline: Timeline = ["!cat @at_popup/be", "\t", "\r"]

screen_contains = (_COMMAND,)
