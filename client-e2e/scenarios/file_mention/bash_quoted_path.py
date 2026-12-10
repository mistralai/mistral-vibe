"""In `!` mode, Tab on a path with a space quotes it for a POSIX shell."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline

_COMMAND = "cat 'shell_quoting/My Notes.md'"

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {"session/shellCommand": [manual_shell(_COMMAND, entry_id="$operationId")]}

timeline: Timeline = ["!cat @shell_quoting/My", "\t", "\r"]

screen_contains = (_COMMAND,)
