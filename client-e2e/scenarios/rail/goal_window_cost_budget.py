"""The goal window's stats line ends with the estimated cost against the goal's cost budget."""

from __future__ import annotations

from e2e.app_server.events import goal, goal_updated
from e2e.app_server.scenario import Timeline
from scenarios.goal._fixtures import RUNNING_COST
from scenarios.rail._fixtures import CTRL_X, SETUP, handshake

__all__ = ["handshake"]

_BUDGETED = goal(cost=RUNNING_COST, cost_budget_usd=2.0)

timeline: Timeline = [*SETUP, goal_updated(_BUDGETED), CTRL_X, "g"]

screen_contains = ("12.5K / 50K tokens · ~$1.42 / $2.00 · 4m",)
