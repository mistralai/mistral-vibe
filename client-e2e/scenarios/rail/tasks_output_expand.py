"""Ctrl+F grows the output window to the terminal's height, so far more of the output shows; the next window stays expanded."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, handshake

__all__ = ["handshake"]

CTRL_F = "\x06"

timeline: Timeline = [
    *SETUP,
    CTRL_X,
    "b",
    DOWN,
    "\r",
    CTRL_F,
    take_snapshot("output"),
    "\t",
]

screen_contains = ("Goal active", "Ctrl+F collapse  Esc close")
