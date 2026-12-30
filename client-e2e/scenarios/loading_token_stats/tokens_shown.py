"""The loading line counts the turn's output tokens beside its elapsed time, muted."""

from __future__ import annotations

from e2e.app_server.events import reasoning, reasoning_delta, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

screen_contains = ("(0s ↓1.2k Esc/Ctrl+C to interrupt)",)

timeline: Timeline = [
    "think about it\r",
    turn_started(),
    user_msg("think about it"),
    reasoning("Weighing ", generation_status="in_progress", entry_id="r1"),
    reasoning_delta("r1", "the trade-offs. " * 300),
    {"release": 5},
    take_snapshot(),
]
