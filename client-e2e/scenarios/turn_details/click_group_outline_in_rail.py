"""A click on the outline of a tool group open inside a `Worked for` group folds the tool group only."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE

_EXPAND = "\x1b[<0;5;11M\x1b[<0;5;11m"
_OPEN_GROUP = "\x1b[<0;7;15M\x1b[<0;7;15m"
# The tool group's `└`, right of the `Worked for` rail.
_GROUP_OUTLINE = "\x1b[<0;3;17M\x1b[<0;3;17m"

timeline: Timeline = [*worked_turn(), _EXPAND, _OPEN_GROUP, _GROUP_OUTLINE]

screen_rows = {
    10: "⏷ Worked for 1m 12s · 2 messages · 3 tool calls",
    14: "│ ⏵ Ran 2 commands",
}
screen_excludes = ("Ran cat test_auth.py",)
