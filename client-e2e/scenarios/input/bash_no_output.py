"""A manual `!` command that prints nothing settles as a quiet success, with no error row."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {"session/shellCommand": [manual_shell("true", entry_id="$operationId")]}

# The lone manual result shows open, with no click to unfold it.
timeline: Timeline = ["!true\r"]

screen_contains = ("Ran true", "(no content)")
screen_excludes = ("Error:", "Command failed")
