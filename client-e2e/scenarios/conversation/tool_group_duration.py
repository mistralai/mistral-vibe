"""A settled tool group's header ends with the time from its first call to its last result."""

from __future__ import annotations

from e2e.app_server.events import (
    AppServerEvent,
    assistant_msg,
    bash,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_PROMPT = "run the slow checks"
_START = 1_787_593_260_000


def _timed(event: AppServerEvent, created_s: float, updated_s: float) -> AppServerEvent:
    """Stamp the event's entry with creation and update times, in seconds after the start."""
    entry = event["params"]["entry"]
    entry["createdAt"] = _START + int(created_s * 1_000)
    entry["updatedAt"] = _START + int(updated_s * 1_000)
    return event


timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    _timed(bash("make lint", "ok"), 1, 4),
    _timed(bash("make test", "ok"), 5, 73.5),
    assistant_msg("Both checks pass. Running the quick one."),
    bash("echo done", "done"),
    bash("echo again", "again"),
    assistant_msg("Done."),
    turn_completed(),
]

# The quick group, stamped with one timestamp, shows no duration.
screen_rows = {10: "⏵ Ran 2 commands · 1m 12s", 14: "⏵ Ran 2 commands"}
