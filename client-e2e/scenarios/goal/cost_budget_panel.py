"""`/goal` shows the estimated cost against the goal's cost budget, with its gauge, and warns that the budget does not count unpriced models."""

from __future__ import annotations

from e2e.app_server.events import goal
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.goal._fixtures import RUNNING_COST, started_with

handshake = started_with(goal(cost=RUNNING_COST, cost_budget_usd=2.0))

timeline: Timeline = ["/goal\r", take_snapshot()]

screen_contains = (
    "Cost    ~$1.42 / $2.00  ",
    "Partial estimate. The cost budget doesn't count unpriced models: GLM 5.3.",
    "GLM 5.3 (unpriced)",
)
