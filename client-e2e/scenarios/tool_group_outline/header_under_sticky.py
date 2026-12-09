"""An outline click with the tool group header under the pinned prompt lands the folded header below it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.tool_group_outline.header_hidden import at_top

_DOWN = "\x1b[<65;10;12M"
# The group's `│` on the first row below the pinned `> go` prompt, which covers the group header.
_GROUP_OUTLINE = "\x1b[<0;1;3M\x1b[<0;1;3m"

timeline: Timeline = [*at_top, *[_DOWN] * 5, _GROUP_OUTLINE]

screen_rows = {2: "⏵ Ran 6 commands"}
screen_excludes = ("line a0",)
