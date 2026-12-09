"""Ctrl+X over a question enters navigation mode with the rail's letters; the question box stays under the rail."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X
from scenarios.rail._question import ASKED, QUESTION, env, handshake

__all__ = ["env", "handshake"]

timeline: Timeline = [*ASKED, CTRL_X, take_snapshot()]

screen_contains = (QUESTION, "Esc leave")
