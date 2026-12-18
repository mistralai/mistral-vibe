"""An outside-workspace file approval displays its resolved path, offers once/deny only, and sends allowOutsideDefaultScope on Allow once."""

from __future__ import annotations

from e2e.app_server.events import (
    tool_approval,
    tool_approval_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import AppServerEvent, Timeline, take_snapshot

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}

_ARGS = {"filePath": "../outside/note.txt", "content": "hello outside\n"}
_RESOLVED = "/tmp/outside/note.txt"
_CHOICES = ["approve", "deny", "cancel_turn"]


def _mark_outside(event: AppServerEvent) -> AppServerEvent:
    entry = event["params"].get("callback") or event["params"]["entry"]
    entry["detail"]["choices"] = list(_CHOICES)
    entry["detail"]["resolvedPath"] = _RESOLVED
    entry["detail"]["outsideDefaultScope"] = True
    return event


timeline: Timeline = [
    "write outside\r",
    turn_started(),
    user_msg("write outside"),
    _mark_outside(
        tool_approval_added(
            "write_file", "file_write", _ARGS, callback_id="callback-outside-scope"
        )
    ),
    _mark_outside(
        tool_approval(
            "write_file",
            "file_write",
            _ARGS,
            callback_id="callback-outside-scope",
            choices=_CHOICES,
        )
    ),
    {"release": 5},
    "3",
    take_snapshot(),
    "1",
]
