"""In `!` mode, Enter runs the command as typed even while the `@` file popup is open."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline

_COMMAND = "ls @at_popup/be"

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {"session/shellCommand": [manual_shell(_COMMAND, entry_id="$operationId")]}

timeline: Timeline = [f"!{_COMMAND}", "\r"]

screen_contains = (_COMMAND,)
screen_excludes = ("beta.md",)
