"""An approval offering only once and deny hides the remembering answers; Esc still denies."""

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

_ARGS = {"command": "git push --force"}

timeline: Timeline = [
    "push it\r",
    turn_started(),
    user_msg("push it"),
    tool_approval_added("bash", "shell", _ARGS, callback_id="callback-once-only"),
    tool_approval(
        "bash",
        "shell",
        _ARGS,
        callback_id="callback-once-only",
        choices=["approve", "deny", "cancel_turn"],
    ),
    {"release": 5},
    "3",
    take_snapshot(),
    "\x1b",
]
