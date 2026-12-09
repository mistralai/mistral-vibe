"""A click on the `Worked for` rail far below its visible header folds the group and keeps the header on its row."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.turn_details._long import HEADER, WHEEL_DOWN, long_turns
from scenarios.turn_details._turns import HANDSHAKE

handshake = HANDSHAKE

# Scrolled so the header sits on SGR row 5; the rail beside a step on SGR row 14.
_RAIL = "\x1b[<0;1;14M\x1b[<0;1;14m"

timeline: Timeline = [*long_turns(), *[WHEEL_DOWN] * 3, _RAIL]

screen_rows = {4: HEADER}
screen_excludes = ("Step 0 thinking line.",)
