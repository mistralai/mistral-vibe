"""Scrolling up keeps the Generating row above the prompt box and pins the prompt; at the bottom no prompt pins."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.sticky_prompt._turns import WHEEL_UP

_REPLY = "\n\n".join(f"The story goes on with line {i:02d}." for i in range(1, 40))

timeline: Timeline = [
    "tell me a story\r",
    turn_started(),
    user_msg("tell me a story"),
    assistant_msg(_REPLY, generation_status="in_progress"),
    take_snapshot(),
    WHEEL_UP * 3,
    take_snapshot(),
]

screen_rows = {0: "> tell me a story"}
screen_contains = ("Generating",)
