"""Home on an empty prompt reaches the conversation's top, and Shift+PageDown pages down from it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.scroll._page_keys import HOME, SHIFT_PAGE_DOWN, TURNS

timeline: Timeline = [*TURNS, HOME, SHIFT_PAGE_DOWN]

screen_contains = ("a15", "b04")
screen_excludes = ("a01", "b05")
