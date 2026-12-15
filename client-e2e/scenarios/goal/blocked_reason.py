"""A goal a failed turn blocked shows its counts on the notice's first row and the server's reason on the next."""

from __future__ import annotations

from e2e.app_server.events import (
    entry_added,
    goal,
    goal_notice,
    goal_updated,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline
from scenarios.goal._fixtures import RUNNING_COST, started_with, with_cost

_MESSAGE = "Goal blocked: the turn failed: boom. Run /goal resume to try again."

handshake = started_with(goal(cost=RUNNING_COST))

timeline: Timeline = [
    "carry on\r",
    turn_started(),
    user_msg("carry on"),
    turn_completed(),
    goal_updated(goal("blocked", cost=RUNNING_COST)),
    entry_added(
        with_cost(
            goal_notice("blocked", _MESSAGE, level="warning", status="blocked"),
            RUNNING_COST,
        )
    ),
]

screen_contains = (
    "! Goal blocked · 12.5K / 50K tokens · ~$1.42 · 4m",
    "  The turn failed: boom. Run /goal resume to try again.",
)
screen_excludes = ("Goal blocked: the turn failed",)
