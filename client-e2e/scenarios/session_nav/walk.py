"""Ctrl+X lands on the newest answer its whole block tinted; Up walks back to the `Worked for` group, then the prompt."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE
_CTRL_X = "\x18"
_UP = "\x1b[A"

timeline: Timeline = [
    *worked_turn(),
    _CTRL_X,
    take_snapshot("answer"),
    _UP,
    take_snapshot("worked_for"),
    _UP,
]
screen_contains = ("↑↓/jk navigate  c copy  r rewind  Esc leave",)
