"""Goal notices split a turn's `Worked for` groups and stay shown, and only a refused goal call paints."""

from __future__ import annotations

import json
from typing import Any

from e2e.app_server.config import FIXTURE_PATH
from e2e.app_server.effect_fixtures import effect_settled, effect_started
from e2e.app_server.events import (
    assistant_msg,
    bash,
    entry_added,
    goal_notice,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import AppServerEvent, Timeline, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, at

handshake = HANDSHAKE

_START = 1_787_593_260_000
_OBJECTIVE = json.loads((FIXTURE_PATH.parent / "goal_effects.json").read_text())[
    "create"
]["detail"]["input"]["objective"]


def _notice(entry: dict[str, Any], created_ms: int) -> AppServerEvent:
    return at(entry_added(entry), created_ms)


timeline: Timeline = [
    "set a goal\r",
    turn_started(),
    at(user_msg("set a goal"), _START),
    assistant_msg("Setting the goal first."),
    effect_started("goal_effects.json", "create"),
    effect_settled("goal_effects.json", "create"),
    _notice(
        goal_notice("set", f"Goal set: {_OBJECTIVE}", objective=_OBJECTIVE),
        _START + 10_000,
    ),
    bash("cat settings.py", "class Settings: ..."),
    effect_started("goal_effects.json", "create_refused"),
    effect_settled("goal_effects.json", "create_refused"),
    effect_started("goal_effects.json", "complete"),
    effect_settled("goal_effects.json", "complete"),
    at(assistant_msg("Migrated every settings screen."), _START + 72_500),
    turn_completed(),
    _notice(
        goal_notice(
            "completed",
            f"Goal complete: {_OBJECTIVE}",
            objective=_OBJECTIVE,
            status="complete",
            tokens_used=40_000,
            time_used_seconds=72,
        ),
        _START + 73_000,
    ),
    take_snapshot("collapsed"),
    "\x0f",
]

screen_contains = (
    "Worked for 10s · 1 message",
    "◆ Goal set · Migrate every settings screen",
    "Worked for 1m 2s · 2 tool calls",
    "✓ Goal complete · 40K tokens · 1m",
    "goal: Ship the release notes",
)
screen_excludes = ("Set goal: Migrate", "Completed the goal")
