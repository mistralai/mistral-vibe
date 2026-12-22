"""Enter on the Main row from the main conversation closes the subagent list and returns the caret to the input."""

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

screen_contains = ("◐ 1 agent",)
screen_excludes = ("Main conversation",)
screen_cursor = (37, 2)

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    subagent("find the grouping code"),
    child_session_updated(),
    turn_completed(),
    "\x18",  # Ctrl+X — navigation mode, on the newest conversation item
    "\x1b[B",  # Down — the rail's first chip, its agents item
    "\r",  # Enter — open the list on the Main row
    "\x1b[B",  # Down — highlight the child row
    "\x1b[A",  # Up — back to the Main row, the conversation already shown
    "\r",  # Enter — the list closes, the caret goes back to the input
]
