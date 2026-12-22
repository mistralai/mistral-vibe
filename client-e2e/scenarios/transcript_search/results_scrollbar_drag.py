"""Dragging the transcript Search results list's scrollbar scrolls the results."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_REPLY = "\n\n".join(
    f"Finding number {index:02d} mentions the token." for index in range(1, 41)
)

_PRESS = "\x1b[<0;118;36M"
_DRAG = "\x1b[<32;118;20M"
_RELEASE = "\x1b[<0;118;20m"

timeline: Timeline = [
    "list findings\r",
    turn_started(),
    user_msg("list findings"),
    assistant_msg(_REPLY),
    turn_completed(),
    "/find token\r",
    _PRESS,
    _DRAG,
    _RELEASE,
]
screen_contains = ("assistant Finding number 01",)
screen_excludes = ("assistant Finding number 40",)
