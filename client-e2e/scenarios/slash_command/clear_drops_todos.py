"""`/clear` hides the old conversation and todos the server carries over, so the rail's todo item goes too."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    cleared_state,
    todo,
    todo_item,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_turn = [
    user_msg("plan it"),
    todo([
        todo_item("1", "Write the parity suite", "completed"),
        todo_item("2", "File the follow-ups", "in_progress"),
    ]),
    assistant_msg("Planned."),
]

handshake = {"session/history/clear": {"state": cleared_state(*_turn)}}

timeline: Timeline = [
    "plan it\r",
    turn_started(),
    *_turn,
    turn_completed(),
    "/clear\r",
    take_snapshot(),
]

screen_contains = ("New conversation started.",)
screen_excludes = ("plan it", "Planned.", "File the follow-ups", "≡ 1/2")
