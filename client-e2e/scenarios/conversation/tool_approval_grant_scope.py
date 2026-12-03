"""An approval names each remembering answer's own grant scopes."""

from __future__ import annotations

from e2e.app_server.events import (
    tool_approval,
    tool_approval_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}

_ARGS = {"command": "grep -rn TODO src"}

timeline: Timeline = [
    "find the todos\r",
    turn_started(),
    user_msg("find the todos"),
    tool_approval_added("bash", "shell", _ARGS, callback_id="callback-scope"),
    tool_approval(
        "bash",
        "shell",
        _ARGS,
        callback_id="callback-scope",
        grant_scopes={
            "approve_for_session": [
                {"kind": "command_prefix", "subject": "grep"},
                {"kind": "exact_command", "subject": "grep -rn TODO src"},
            ],
            "approve_permanently": [
                {"kind": "exact_command", "subject": "grep -rn TODO src"}
            ],
        },
    ),
    {"release": 5},
    take_snapshot(),
    "2",
]
