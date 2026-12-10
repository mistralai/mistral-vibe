"""Scrolled up, Ctrl+X lands on the newest item on screen without scrolling: `c` copies the first answer."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.scroll._page_keys import PAGE_UP, TURNS

_CTRL_X = "\x18"

timeline: Timeline = [*TURNS, PAGE_UP, PAGE_UP, _CTRL_X, "c"]

expected_clipboard = "\n\n".join(f"a{index:02d}" for index in range(1, 25))
screen_excludes = ("b24",)
