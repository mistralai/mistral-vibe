"""Ctrl+X swaps each rail glyph for its jump letter without moving anything; the letters stay through the mode: Down reaches the chips, and four Rights wrap back to the first item."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, DOWN, RIGHT, SETUP, handshake

__all__ = ["handshake"]

timeline: Timeline = [
    *SETUP,
    CTRL_X,
    take_snapshot("agents"),
    DOWN,
    *[RIGHT] * 4,
    take_snapshot("wrapped"),
]

screen_contains = ("s 1 agent · b 2 tasks · g goal 4m · t 1/3",)
screen_excludes = ("◐ 1 agent",)
