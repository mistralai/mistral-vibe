"""With a weekly limit, the usage app shows its gauge and note, and when Vibe Code runs again; another window is left out."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.usage._shared import handshake

handshake = handshake({
    "usagePercentage": 42.4,
    "resetAt": "2027-01-01T00:00:00Z",
    "paygEnabled": False,
    "windows": [
        {"name": "week", "usagePercentage": 100.0, "resetsAt": "2026-12-21T09:00:00Z"},
        {"name": "day", "usagePercentage": 100.0, "resetsAt": "2026-12-25T09:00:00Z"},
    ],
})
request_methods = {"account/read"}

timeline: Timeline = ["/usage\r", take_snapshot()]

screen_contains = (
    "Vibe plan  Pro",
    "Month",
    "42% used",
    "Resets on 1 Jan 2027 · Vibe Code is paused until Mon 21 Dec, 09:00 UTC",
    "Week",
    "100% used",
    "Resets Mon 21 Dec, 09:00 UTC",
    "Agent Statistics",
)
screen_excludes = ("Day ", "25 Dec")
