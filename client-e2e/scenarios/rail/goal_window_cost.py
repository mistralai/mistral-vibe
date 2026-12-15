"""The goal window's stats line ends with the goal's estimated cost."""

from __future__ import annotations

from e2e.app_server.events import goal, goal_updated
from e2e.app_server.scenario import Timeline
from scenarios.goal._fixtures import RUNNING_COST
from scenarios.rail._fixtures import CTRL_X, SETUP, handshake

__all__ = ["handshake"]

timeline: Timeline = [*SETUP, goal_updated(goal(cost=RUNNING_COST)), CTRL_X, "g"]

screen_contains = ("12.5K / 50K tokens · ~$1.42 · 4m",)
