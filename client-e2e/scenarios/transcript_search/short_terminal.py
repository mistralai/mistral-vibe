"""On a short 16-row terminal the Search rail window stays compact so the transcript remains readable."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE

timeline: Timeline = [
    *worked_turn(),
    resize(16, 100),
    "/find retry\r",
    take_snapshot("short"),
]

screen_contains = ("Search 2/2", "Fixed: the token now refreshes before the retry.")
