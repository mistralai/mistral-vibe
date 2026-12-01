"""Right unfolds the `Worked for` group, a second Right steps onto its first step; Left climbs back to the group, Left folds it, and Space unfolds it again."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, worked_turn

handshake = HANDSHAKE
_CTRL_X = "\x18"
_UP = "\x1b[A"
_RIGHT = "\x1b[C"
_LEFT = "\x1b[D"

timeline: Timeline = [
    *worked_turn(),
    _CTRL_X,
    _UP,
    _RIGHT,
    take_snapshot("unfolded"),
    _RIGHT,
    take_snapshot("first_step"),
    _LEFT,
    _LEFT,
    take_snapshot("folded"),
    " ",
]
screen_contains = (
    "Let me look at the test first.",
    "↑↓←→/hjkl navigate  Space/Enter toggle  Esc leave",
)
