"""In a draft, PageUp and Home move the caret first; PageUp pages the conversation once the caret cannot move."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.scroll._page_keys import DRAFT_EDGE

timeline: Timeline = DRAFT_EDGE

# One page up, not two: the first PageUp and Home only edited the draft.
screen_contains = ("YoneX", "b08")
screen_excludes = ("b09",)
