"""A long goal: its settled call paints nothing, and its notice wraps the whole objective."""

from __future__ import annotations

import json

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.effect_fixtures import effect_settled, effect_started
from e2e.app_server.events import (
    entry_added,
    goal_notice,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_OBJECTIVE = json.loads((FIXTURE_PATH.parent / "goal_effects.json").read_text())[
    "create"
]["detail"]["input"]["objective"]

timeline: Timeline = [
    "set a goal\r",
    turn_started(),
    user_msg("set a goal"),
    effect_started("goal_effects.json", "create"),
    effect_settled("goal_effects.json", "create"),
    entry_added(goal_notice("set", f"Goal set: {_OBJECTIVE}", objective=_OBJECTIVE)),
    turn_completed(),
    take_snapshot(),
]

screen_contains = (
    "  the legacy form helpers once nothing imports them before the release cut",
)
screen_excludes = ("Set goal",)
