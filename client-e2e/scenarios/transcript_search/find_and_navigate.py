"""/find opens Search with the input at the bottom, matches oldest-to-newest with the latest selected, Up steps older, and Enter jumps and closes."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE
_UP = "\x1b[A"

timeline: Timeline = [
    *worked_turn(),
    "/find token\r",
    take_snapshot("results"),
    _UP,
    "\r",
]

screen_contains = (
    "The token expires during the retry. Patching it.",
    "Fixed: the token now refreshes before the retry.",
    "⌕ search",
)
screen_excludes = ("Search 1/2",)
