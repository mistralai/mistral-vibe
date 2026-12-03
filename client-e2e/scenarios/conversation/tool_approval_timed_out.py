"""Server-expired tool approval dismisses the prompt and logs a timeout notice."""

from __future__ import annotations

from e2e.app_server.events import (
    tool_approval,
    tool_approval_added,
    tool_approval_expired,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}

timeline: Timeline = [
    "run the command\r",
    turn_started(),
    user_msg("run the command"),
    tool_approval_added(
        "bash",
        "shell",
        {"command": "touch marker.txt"},
        callback_id="callback-timeout-1",
    ),
    tool_approval(
        "bash",
        "shell",
        {"command": "touch marker.txt"},
        callback_id="callback-timeout-1",
        request_id=9001,
    ),
    tool_approval_expired(
        callback_id="callback-timeout-1",
        reason="Tool approval timed out after 5m: the user did not respond in time.",
    ),
    turn_completed(),
]

screen_contains = ["Approval timed out after 5m: bash was denied"]
screen_excludes = ["Allow once", "Deny"]
