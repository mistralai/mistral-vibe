"""A `/compact` queued behind a turn waits for a `!` command still running when the turn ends."""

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
screen_contains = ("sleep 10", "/compact", "Running command")
screen_excludes = ("cannot be queued", "Compacted summary")

# The turn holds its completion until the command runs and `/compact` is queued behind the turn.
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    "!sleep 10\r",
    "/compact\r",
    {"release": 1},
]
