"""A click on the rail of an expanded `Worked for` group, beside a message, folds the group."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE

_EXPAND = "\x1b[<0;5;11M\x1b[<0;5;11m"
# The rail's `│` beside the first message, which does not fold itself.
_RAIL = "\x1b[<0;1;13M\x1b[<0;1;13m"

timeline: Timeline = [*worked_turn(), _EXPAND, _RAIL]

screen_rows = {10: "⏵ Worked for 1m 12s · 2 messages · 3 tool calls"}
screen_excludes = ("Let me look at the test first.",)
