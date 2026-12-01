"""Opening the subagent list from the rail collapses the composer selection to its caret."""

from __future__ import annotations

from e2e.app_server.events import (
    child_session_updated,
    subagent,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_PROMPT = "delegate the investigation"
_SHIFT_LEFT = "\x1b[1;2D"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    subagent("find the grouping code"),
    child_session_updated(context_tokens=2_500),
    turn_completed(),
    "draft text",
    _SHIFT_LEFT * 4,
    "\x1b[<0;112;34M\x1b[<0;112;34m",  # click the rail's subagents item: the list takes focus on Main
    "\x1b",  # Esc: the list closes and focus returns to the input
    "X",
]

# A surviving selection would be replaced by the typed key: "draft X".
screen_contains = ("draft Xtext",)
