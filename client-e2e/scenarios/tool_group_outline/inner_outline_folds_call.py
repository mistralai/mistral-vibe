"""A click on a call's own outline inside an open tool group folds that call only."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.tool_group_outline._turn import grouped_turn

# The first call's own `│`, right of the group's outline.
_CALL_OUTLINE = "\x1b[<0;3;13M\x1b[<0;3;13m"

timeline: Timeline = [*grouped_turn(), _CALL_OUTLINE]

screen_rows = {10: "⏷ Ran 3 commands", 11: "│ ⏵ Ran ls", 12: "│ ⏷ Ran pwd"}
screen_excludes = ("alpha",)
