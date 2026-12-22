"""A Vibe plan past its weekly included usage is told what ran out and to enable pay-as-you-go, never to add credit."""

from __future__ import annotations

from e2e.app_server.events import (
    goal,
    goal_updated,
    turn_failed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.goal._fixtures import started_with

handshake = started_with(goal()) | {
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "chat", "name": "PRO", "title": "Pro"},
            "planOffer": None,
            "rateLimitAction": None,
            "budget": {"usagePercentage": 60.0, "paygEnabled": False},
        }
    }
}

timeline: Timeline = [
    "keep going\r",
    turn_started(),
    user_msg("keep going"),
    goal_updated(goal("usage_limited")),
    turn_failed(
        code="usage_limit",
        message="You've used your weekly included Vibe usage. Enable pay-as-you-go to keep going.",
    ),
    take_snapshot(),
]

screen_contains = (
    "You've used your weekly included Vibe usage.",
    "admin.mistral.ai",
    "goal out of usage",
)
screen_excludes = ("Add credit", "Run /retry")
