"""The jump-to-bottom chip names the key that jumps there: End on an empty prompt, Ctrl+End over a draft."""

from __future__ import annotations

from e2e.app_server.events import paste
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.scroll._page_keys import CTRL_END, END, PAGE_UP, TURNS

timeline: Timeline = [
    *TURNS,
    PAGE_UP,
    take_snapshot(),
    END,
    paste("draft"),
    PAGE_UP,
    take_snapshot(),
    CTRL_END,
]

screen_contains = ("b24", "draft")
screen_excludes = ("Jump to bottom",)
