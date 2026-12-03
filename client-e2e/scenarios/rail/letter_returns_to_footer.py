"""From the footer, `g` opens the goal window; Esc closes it back onto the footer target the letter jumped from."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, DOWN, ESCAPE, SETUP, handshake

__all__ = ["handshake"]

timeline: Timeline = [*SETUP, CTRL_X, DOWN, DOWN, "g", ESCAPE, take_snapshot("footer")]

screen_excludes = ("Goal active",)
