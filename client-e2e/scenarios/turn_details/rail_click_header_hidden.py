"""A click on the `Worked for` rail with its header scrolled out folds the group and lands the header just above the pointer."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.turn_details._long import HEADER, WHEEL_DOWN, long_turns
from scenarios.turn_details._turns import HANDSHAKE

handshake = HANDSHAKE

# Scrolled so the header is above the viewport; the rail on SGR row 12.
_RAIL = "\x1b[<0;1;12M\x1b[<0;1;12m"

timeline: Timeline = [*long_turns(), *[WHEEL_DOWN] * 8, _RAIL]

screen_rows = {10: HEADER}
screen_excludes = ("Step 4 thinking line.",)
