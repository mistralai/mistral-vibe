"""A `Worked for` rail click beside a step that starts under the pinned prompt lands the folded header below it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.turn_details._long import HEADER, WHEEL_DOWN, long_turns
from scenarios.turn_details._turns import HANDSHAKE

handshake = HANDSHAKE

# The rail on the first row below the pinned `> go` prompt, beside `Step 1`, the header far above.
_RAIL = "\x1b[<0;1;3M\x1b[<0;1;3m"

timeline: Timeline = [*long_turns(), *[WHEEL_DOWN] * 6, _RAIL]

screen_rows = {2: HEADER}
screen_excludes = ("Step 1 thinking line.",)
