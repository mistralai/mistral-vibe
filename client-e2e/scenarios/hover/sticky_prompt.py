"""Hovering the pinned prompt tints its rows but not the separator line under them."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import hover
from scenarios.sticky_prompt._turns import WHEEL_UP, tall_reply, turn

timeline: Timeline = [
    *turn("hi", tall_reply("a", 4)),
    *turn("more", tall_reply("b", 24)),
    WHEEL_UP * 3,
    hover(30, 1),
    take_snapshot(),
]

screen_contains = ("> more", "b21")
