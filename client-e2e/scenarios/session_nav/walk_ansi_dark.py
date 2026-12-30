"""On ANSI dark the cursor is bright black, a step above the user message's black band, on the answer and on the prompt."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.turn_details._turns import worked_turn

env = {"VIBE_THEME": "ansi-dark"}
handshake = {
    "config/read": {"config": {"theme": "ansi-dark"}},
    "runtime/read": {
        "runtime": {"config": {"collapseTurnDetails": True, "theme": "ansi-dark"}}
    },
}
_CTRL_X = "\x18"
_UP = "\x1b[A"

timeline: Timeline = [
    *worked_turn(),
    _CTRL_X,
    take_snapshot("answer"),
    _UP,
    _UP,
    take_snapshot("prompt"),
]
