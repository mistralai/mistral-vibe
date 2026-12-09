"""A `Worked for` rail click with the header under the pinned prompt lands the folded header below it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.turn_details._long import HEADER, WHEEL_DOWN, long_turns
from scenarios.turn_details._turns import HANDSHAKE

handshake = HANDSHAKE

# The rail on the first row below the pinned `> go` prompt, which covers the header.
_RAIL = "\x1b[<0;1;3M\x1b[<0;1;3m"

timeline: Timeline = [*long_turns(), *[WHEEL_DOWN] * 5, _RAIL]

screen_rows = {2: HEADER}
screen_excludes = ("Step 1 thinking line.",)
