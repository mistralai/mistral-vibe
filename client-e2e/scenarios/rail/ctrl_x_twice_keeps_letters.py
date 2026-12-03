"""Ctrl+X again on the bare rail keeps its letters and its focus."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, SETUP, handshake

__all__ = ["handshake"]

timeline: Timeline = [*SETUP, CTRL_X, CTRL_X]

screen_contains = ("s 1 agent · b 2 tasks · g goal 4m · t 1/3",)
# On the rail the interrupt hint drops Esc, which the rail takes.
screen_excludes = ("◐ 1 agent", "Esc/Ctrl+C")
