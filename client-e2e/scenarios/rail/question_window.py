"""Over a question, Ctrl+X then `t` opens the todo window in the question box's place."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X
from scenarios.rail._question import ASKED, QUESTION, env, handshake

__all__ = ["env", "handshake"]

timeline: Timeline = [*ASKED, CTRL_X, "t"]

screen_contains = ("Todo 1/3", "▶ Run the parity suite")
screen_excludes = (QUESTION,)
