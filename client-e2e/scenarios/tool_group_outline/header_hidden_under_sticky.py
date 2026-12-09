"""An outline click on the first row under the pinned prompt keeps the folded tool group header out from under it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.tool_group_outline.header_hidden import timeline as _scrolled

# The group's `│` on the first conversation row below the pinned `> go` prompt.
_GROUP_OUTLINE = "\x1b[<0;1;3M\x1b[<0;1;3m"

timeline: Timeline = [*_scrolled[:-1], _GROUP_OUTLINE]

screen_contains = ("⏵ Ran 6 commands",)
screen_excludes = ("line a2",)
