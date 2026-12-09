"""PageUp on an empty prompt pages the conversation, less the rows the pinned prompt covers."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.scroll._page_keys import PAGE_UP, TURNS

timeline: Timeline = [*TURNS, PAGE_UP]

# `b10` was the first row under the pinned prompt: the page ends right above it.
screen_contains = ("a21", "b09")
screen_excludes = ("a20", "b10")
