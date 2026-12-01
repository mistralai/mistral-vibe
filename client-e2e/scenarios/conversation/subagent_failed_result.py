"""A subagent Turn that failed shows a row in the conversation, with its error and how to resume it."""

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
_ERROR = "Timed out waiting for the model to send its response (ReadTimeout)."

screen_contains = (
    f"explore-1 failed: {_ERROR}",
    "explore-1 keeps its work so far. Ask the main agent to resume it.",
)
screen_excludes = ("Runtime notification",)

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    subagent("review the app"),
    assistant_msg("I started a reviewer."),
    turn_completed(),
    agent_result("failed", message=_ERROR),
    take_snapshot(),
]
