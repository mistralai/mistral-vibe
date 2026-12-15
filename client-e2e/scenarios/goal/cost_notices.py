"""The completion notice shows the goal's estimated cost between its tokens and time; a continuation shows only its tokens."""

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
from scenarios.goal._fixtures import FINAL_COST, RUNNING_COST, started_with, with_cost

_OBJECTIVE = "Make the parity suite pass"


handshake = started_with(goal(cost=RUNNING_COST))

timeline: Timeline = [
    "carry on\r",
    turn_started(),
    user_msg("carry on"),
    entry_added(
        with_cost(
            goal_notice("continued", "Working on the goal", continuation=1),
            RUNNING_COST,
        )
    ),
    assistant_msg("All tests pass."),
    turn_completed(),
    goal_updated(
        goal("complete", tokens_used=40_000, time_used_seconds=4_320, cost=FINAL_COST)
    ),
    entry_added(
        with_cost(
            goal_notice(
                "completed",
                f"Goal complete: {_OBJECTIVE}",
                objective=_OBJECTIVE,
                status="complete",
                tokens_used=40_000,
                time_used_seconds=4_320,
            ),
            FINAL_COST,
        )
    ),
]

screen_contains = (
    "◆ Working on the goal · continuation 1 · 12.5K / 50K tokens",
    f"✓ Goal complete · 40K tokens · $2.10 · 1h12m · {_OBJECTIVE}",
)

screen_excludes = ("continuation 1 · 12.5K / 50K tokens · ~$1.42",)
