"""Ctrl+X then / opens Search; typing a match inside a collapsed tool output unfolds it and Enter keeps it unfolded."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE
_CTRL_X = "\x18"

timeline: Timeline = [
    *worked_turn(),
    _CTRL_X,
    "/",
    "1 failed",
    take_snapshot("unfolded"),
    "\r",
]

screen_contains = ("1 failed", "pytest test_auth.py", "⌕ search")
screen_excludes = ("Search 1/1",)
