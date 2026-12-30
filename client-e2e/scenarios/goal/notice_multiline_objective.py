"""A multi-line goal: its notice keeps the objective's line breaks and blank lines, each row hung under the label."""

from __future__ import annotations

from e2e.app_server.events import (
    entry_added,
    goal_notice,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_OBJECTIVE = (
    "Refactor the billing module:\n"
    "\n"
    "- move invoices to the new store\n"
    "- drop the legacy form helpers once nothing imports them, keeping the old exports"
    " until every caller has migrated to the new store and the release is cut\n"
)

timeline: Timeline = [
    "set a goal\r",
    turn_started(),
    user_msg("set a goal"),
    entry_added(goal_notice("set", f"Goal set: {_OBJECTIVE}", objective=_OBJECTIVE)),
    turn_completed(),
]

screen_contains = (
    "◆ Goal set · Refactor the billing module:\n\n  - move invoices to the new store\n",
    "\n  - drop the legacy form helpers",
    "\n  the new store and the release is cut\n",
)
screen_excludes = ("module: - move",)
