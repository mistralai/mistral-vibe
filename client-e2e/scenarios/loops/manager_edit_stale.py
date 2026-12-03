"""Saving over a loop changed since the form opened keeps the form and asks to reopen it."""

from __future__ import annotations

from e2e.app_server.events import scheduled_loop
from e2e.app_server.scenario import Timeline

_WEEKDAYS = scheduled_loop(
    "weekdays",
    "Morning review\nReview yesterday's CI.",
    in_seconds=7_200,
    cron="0 9 * * 1-5",
)

handshake = {
    "session/start": {
        "state": {"session": {"harness": "unified", "loops": [_WEEKDAYS]}}
    },
    "loops/update": {
        "error": {
            "code": "conflict",
            "message": "Scheduled loop `weekdays` has changed. Reload before editing.",
        }
    },
}
request_methods = {"loops/update"}

timeline: Timeline = ["/loop\r", "\r", "\r"]

# The draft stays open with the reopen instruction, not the server's wording.
screen_contains = ("Edit loop", "This loop changed elsewhere.")
screen_excludes = ("Reload before editing",)
