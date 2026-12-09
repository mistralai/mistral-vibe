"""A chip click over a question opens its window in the question box's place."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._question import ASKED, QUESTION, env, handshake

__all__ = ["env", "handshake"]

_CLICK_TODO = "\x1b[<0;105;30M\x1b[<0;105;30m"

timeline: Timeline = [*ASKED, _CLICK_TODO]

screen_contains = ("Todo 1/3", "▶ Run the parity suite")
screen_excludes = (QUESTION,)
