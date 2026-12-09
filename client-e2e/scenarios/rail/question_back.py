"""Esc closes the todo window opened over a question back to the rail, then leaves the rail back to the question, which answers again."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, ESCAPE
from scenarios.rail._question import ASKED, env, handshake

__all__ = ["env", "handshake"]

timeline: Timeline = [*ASKED, CTRL_X, "t", ESCAPE, ESCAPE, "2"]

request_methods = frozenset({"callback/result"})
screen_excludes = ("Todo 1/3",)
