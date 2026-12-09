"""A click on an open tool group's outline folds the group, not the call painted beside it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.tool_group_outline._turn import grouped_turn

# The group's `│` beside the first call's output.
_GROUP_OUTLINE = "\x1b[<0;1;13M\x1b[<0;1;13m"

timeline: Timeline = [*grouped_turn(), _GROUP_OUTLINE]

screen_rows = {10: "⏵ Ran 3 commands"}
screen_excludes = ("alpha", "Ran pwd")
