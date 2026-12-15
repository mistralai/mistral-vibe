"""A click on a tool approval option still answers when the pointer drifts along its row, not when it leaves it or lands on a selection."""

from __future__ import annotations

from e2e.app_server.events import (
    tool_approval,
    tool_approval_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline
from e2e.pty.mouse import drag

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}
request_methods = {"callback/result"}
screen_excludes = ("Always allow",)

# Row 35 (1-based) is "3. Always allow"; the drift starts on another cell so it is no double click.
_ARGS = {"command": "printf 'approved\\n'"}

timeline: Timeline = [
    "run the command\r",
    turn_started(),
    user_msg("run the command"),
    tool_approval_added("bash", "shell", _ARGS, callback_id="callback-drift"),
    tool_approval("bash", "shell", _ARGS, callback_id="callback-drift"),
    {"release": 5},
    drag((10, 35), (10, 34)),
    # That drag left a selection over the option: the next click only clears it.
    drag((20, 35), (22, 35)),
    drag((24, 35), (26, 35)),
]
