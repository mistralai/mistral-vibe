"""A subagent Turn that was stopped shows a row with its reason, without the resume hint."""

from __future__ import annotations

from e2e.app_server.events import (
    agent_result,
    assistant_msg,
    subagent,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_PROMPT = "review the app"
_REASON = "interrupted by the user"

screen_contains = (f"explore-1 stopped: {_REASON}",)
screen_excludes = ("keeps its work so far", "Runtime notification")

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    subagent("review the app"),
    assistant_msg("I started a reviewer."),
    turn_completed(),
    agent_result("cancelled", message=_REASON),
    take_snapshot(),
]
