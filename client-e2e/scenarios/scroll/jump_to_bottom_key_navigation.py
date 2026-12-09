"""In navigation mode the jump-to-bottom chip still names End, and End leaves the mode at the bottom of the conversation."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.scroll._page_keys import END, PAGE_UP, TURNS

_CTRL_X = "\x18"

timeline: Timeline = [*TURNS, PAGE_UP, _CTRL_X, take_snapshot(), END]

screen_contains = ("b24",)
screen_excludes = ("Jump to bottom",)
