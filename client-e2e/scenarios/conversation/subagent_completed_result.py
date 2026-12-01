"""A subagent Turn that answered attaches its answer to the spawn row, which unfolds it, and adds no row of its own."""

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
# Clicking the spawn row unfolds the answer attached to it.
_EXPAND_SPAWN = "\x1b[<0;1;10M\x1b[<0;1;10m"

screen_contains = ("Explored review the app", "No issues found.")
screen_excludes = ("failed", "keeps its work so far", "Runtime notification")

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    subagent("review the app"),
    agent_result("completed", output="No issues found."),
    assistant_msg("The reviewer found no issues."),
    turn_completed(),
    _EXPAND_SPAWN,
    take_snapshot(),
]
