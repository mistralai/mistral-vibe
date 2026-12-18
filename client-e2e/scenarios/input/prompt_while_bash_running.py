"""A prompt typed while a manual `!` command runs is queued behind it; another `!` is refused."""

from __future__ import annotations

from e2e.app_server.events import manual_shell
from e2e.app_server.scenario import Timeline, take_snapshot

_running = manual_shell("sleep 10", entry_id="$operationId")
_running["params"]["entry"]["generationStatus"] = "in_progress"
_running["params"]["entry"]["state"] = {"status": "running", "outputText": ""}

handshake = {"session/shellCommand": {"accepted": True, "lastEventId": 0}}
on_request = {"session/shellCommand": [_running]}

timeline: Timeline = [
    "!sleep 10\r",
    "what did it print?\r",
    take_snapshot("queued"),
    "!echo again",
    "\r",
]

screen_contains = (
    "sleep 10",
    "what did it print?",
    "Queued",
    "Shell commands cannot be queued",
    "! echo again",
)
screen_excludes = ("Input cannot be queued",)
