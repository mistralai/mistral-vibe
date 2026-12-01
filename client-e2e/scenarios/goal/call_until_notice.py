"""A settled goal call shows until the turn's end records its goal notice, which then replaces it."""

from __future__ import annotations

from e2e.app_server.effect_fixtures import effect_settled, effect_started
from e2e.app_server.events import (
    assistant_msg,
    entry_added,
    goal_notice,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

timeline: Timeline = [
    "finish the goal\r",
    turn_started(),
    user_msg("finish the goal"),
    effect_started("goal_effects.json", "complete"),
    effect_settled("goal_effects.json", "complete"),
    assistant_msg("Wrapping up the remaining notes."),
    turn_completed(),
    entry_added(
        goal_notice(
            "completed",
            "Goal complete: Ship the release notes",
            objective="Ship the release notes",
            status="complete",
            tokens_used=40_000,
            time_used_seconds=72,
        )
    ),
    {"release": 5},
    take_snapshot("before_notice"),
    {"release": 3},
]

screen_contains = ("✓ Goal complete · 40K tokens · 1m · Ship the release notes",)
screen_excludes = ("Completed the goal",)
