"""Typing ! at the very first character of written text opens shell mode, keeps the text, and Enter runs it."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {
    "session/shellCommand": [manual_shell("printf hello", entry_id="$operationId")]
}

timeline: Timeline = ["printf hello", "\x01!", "\r"]

screen_contains = ("Ran printf hello", "(no content)")
screen_excludes = ("Error:", "Command failed")
