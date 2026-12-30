"""When the token count would push the loading line onto an extra row, it drops first."""

from __future__ import annotations

from e2e.app_server.events import reasoning, reasoning_delta, turn_started, user_msg
from e2e.app_server.scenario import Timeline, resize

screen_contains = ("(0s Esc/Ctrl+C to interrupt)",)
screen_excludes = ("↓",)

timeline: Timeline = [
    "think about it\r",
    turn_started(),
    user_msg("think about it"),
    reasoning("Weighing ", generation_status="in_progress", entry_id="r1"),
    reasoning_delta("r1", "the trade-offs. " * 300),
    {"release": 5},
    resize(24, 30),
]
