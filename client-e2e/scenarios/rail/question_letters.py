"""Ctrl+X over a question enters navigation mode with the rail's letters; the question box stays under the rail."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot
from scenarios.rail._fixtures import CTRL_X
from scenarios.rail._question import ASKED, QUESTION, env, handshake

__all__ = ["env", "handshake"]

# advance only adds a fenced redraw, whose frame has settled hints; no UI time matters.
timeline: Timeline = [*ASKED, CTRL_X, advance(100), take_snapshot()]

screen_contains = (QUESTION, "Space/Enter toggle", "Esc leave")
