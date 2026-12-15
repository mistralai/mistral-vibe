"""A goal whose cost reaches its cost budget stops, and its notice names that budget and shows the cost against it."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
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

_REACHED = {**RUNNING_COST, "amountUsd": 2.04}

_STOPPED = with_cost(
    goal_notice(
        "budget_limited", "Goal stopped: cost budget reached", status="budget_limited"
    ),
    _REACHED,
    2.0,
)
_STOPPED["detail"]["reachedBudget"] = "cost"

handshake = started_with(goal(cost=RUNNING_COST, cost_budget_usd=2.0))

timeline: Timeline = [
    "carry on\r",
    turn_started(),
    user_msg("carry on"),
    assistant_msg("Still fixing the suite."),
    turn_completed(),
    goal_updated(
        goal(
            "budget_limited", cost=_REACHED, cost_budget_usd=2.0, reached_budget="cost"
        )
    ),
    entry_added(_STOPPED),
]

screen_contains = (
    "! Goal stopped: cost budget reached · 12.5K / 50K tokens · ~$2.04 / $2.00 · 4m",
)
