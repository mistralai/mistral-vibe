"""Esc cancels Search and restores the pre-search folds in a single keypress."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE
_ESC = "\x1b[27u"

timeline: Timeline = [
    *worked_turn(),
    "/find 1 failed\r",
    take_snapshot("preview"),
    _ESC,
    take_snapshot("restored"),
]

screen_contains = ("⏵ Worked for", "⌕ search")
screen_excludes = ("1 failed", "Search 1/1")
