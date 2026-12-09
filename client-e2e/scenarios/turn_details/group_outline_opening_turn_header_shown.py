"""An outline click on a tool group opening a `Worked for` turn keeps its shown header on its row, the turn header pinned over."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.turn_details._turns import HANDSHAKE
from scenarios.turn_details.group_outline_opening_turn import at_top

handshake = HANDSHAKE

_DOWN = "\x1b[<65;10;12M"
# The group's `│` beside `Ran echo 1`, the group header shown on row 3 and the turn header under the pinned prompt.
_GROUP_OUTLINE = "\x1b[<0;3;10M\x1b[<0;3;10m"

timeline: Timeline = [*at_top, *[_DOWN] * 12, _GROUP_OUTLINE]

screen_rows = {3: "│ ⏵ Ran 4 commands"}
screen_excludes = ("line a1",)
