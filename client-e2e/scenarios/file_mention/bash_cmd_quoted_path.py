"""In `!` mode, a server whose shell is cmd.exe gets double-quoted paths with backslashes."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline

_COMMAND = r'type "shell_quoting\My Notes.md"'

handshake = {
    "initialize": {"shellCommandSyntax": "cmd"},
    "session/shellCommand": {"accepted": True, "lastEventId": 0},
}
on_request = {"session/shellCommand": [manual_shell(_COMMAND, entry_id="$operationId")]}

timeline: Timeline = ["!type @shell_quoting/My", "\t", "\r"]

screen_contains = (_COMMAND,)
