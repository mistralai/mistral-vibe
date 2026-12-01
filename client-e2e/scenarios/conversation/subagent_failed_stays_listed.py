"""Once its batch ends a failed and a waiting subagent stay listed; a stopped one leaves."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    child_session_updated,
    subagent,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_PROMPT = "delegate three investigations"
_FAILED_ID, _FAILED_NAME = "child-session-2", "explore-2"
_STOPPED_ID, _STOPPED_NAME = "child-session-3", "explore-3"

screen_contains = (
    "Explore (Explore 1) [ready]",
    "Explore (Explore 2) [failed]",
    "One investigation failed.",
)
screen_excludes = ("Explore 3", "subagent waiting")

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    subagent("find the grouping code"),
    child_session_updated(),
    child_session_updated(child_session_id=_FAILED_ID, name=_FAILED_NAME),
    child_session_updated(child_session_id=_STOPPED_ID, name=_STOPPED_NAME),
    child_session_updated("idle"),
    child_session_updated("archived", child_session_id=_STOPPED_ID, name=_STOPPED_NAME),
    child_session_updated("failed", child_session_id=_FAILED_ID, name=_FAILED_NAME),
    assistant_msg("One investigation failed."),
    turn_completed(),
    "\x18",  # Ctrl+X — navigation mode, on the newest conversation item
    "\x1b[B",  # Down — the rail's first chip, its agents item
    "\r",  # Enter — open the subagent list
]
