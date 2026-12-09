"""In a draft, End still moves the caret, and Ctrl+End returns the conversation to the bottom."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.scroll._page_keys import CTRL_END, DRAFT_EDGE, END

timeline: Timeline = [*DRAFT_EDGE, END, "Z", CTRL_END]

screen_contains = ("YoneXZ", "b24")
screen_excludes = ("Jump to bottom",)
