"""Bash mode owns its prefix, resets on Backspace, dispatches shell input, and shows its result open."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}

on_request = {
    "session/shellCommand": [
        manual_shell(
            "printf hello",
            "old\r\x1b[31mhello\x1b[0m\x1b]0;hidden\x07\x00\x08\x7f",
            entry_id="$operationId",
        )
    ]
}


# Fold the open result, then unfold it again from the same header row, one column
# over so the second press does not chain into a double click.
_COLLAPSE = "\x1b[<0;1;8M\x1b[<0;1;8m"
_EXPAND = "\x1b[<0;2;8M\x1b[<0;2;8m"

timeline: Timeline = [
    "!",
    "\x7f",
    "!   \r",
    "!printf hello\r",
    _COLLAPSE,
    _EXPAND,
    take_snapshot(),
]
