"""A `!` command still running when its turn ends takes the line and Esc while a prompt waits behind it."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    manual_shell,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_running = manual_shell("sleep 10", entry_id="$operationId")
_running["params"]["entry"]["generationStatus"] = "in_progress"
_running["params"]["entry"]["state"] = {"status": "running", "outputText": ""}

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {"session/shellCommand": [_running]}
screen_contains = ("sleep 10", "next", "Running command")
screen_excludes = ("cannot be queued", "Interrupted")

# The turn holds its completion until the command runs and a prompt is queued behind the turn.
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    "!sleep 10\r",
    "next\r",
    {"release": 1},
    "\x1b",
]
