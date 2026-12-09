"""Down from the conversation reaches the first chip; Left wraps past search to the todo list, whose Enter opens the todo window under the rail."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, DOWN, LEFT, SETUP, handshake

__all__ = ["handshake"]

timeline: Timeline = [*SETUP, CTRL_X, DOWN, LEFT, LEFT, "\r", take_snapshot()]

screen_contains = ("Todo 1/3", "Run the parity suite")
