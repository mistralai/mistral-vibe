"""`/goal` shows the goal's estimated cost, what the estimate counts, and each model's share."""

from __future__ import annotations

from e2e.app_server.events import goal
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.goal._fixtures import RUNNING_COST, started_with

handshake = started_with(goal(cost=RUNNING_COST))

timeline: Timeline = ["/goal\r", take_snapshot()]

screen_contains = (
    "Time    4m",
    "Cost    ~$1.42",
    "Partial estimate from configured model rates. Excludes unpriced models: GLM 5.3.",
    "Claude Opus 5.5 $1.30",
    "Mistral Large 4 $0.12",
    "GLM 5.3 (unpriced)",
)
