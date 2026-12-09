"""Render optional per-question `context` muted under the bold `ask_user_question` title."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question,
    ask_user_question_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}
screen_contains = (
    "Should I enqueue PR #90905 now?",
    "CI is green on dashboard-prs and lgtm passed.",
    "Enqueue now",
)

_QUESTIONS = [
    {
        "question": "Should I enqueue PR #90905 now?",
        "context": "CI is green on dashboard-prs and lgtm passed.\nNo human approval yet.",
        "options": [
            {"label": "Enqueue now", "description": "Add to the merge queue."},
            {"label": "Wait", "description": "Hold for a human review."},
        ],
    }
]

timeline: Timeline = [
    "check pr\r",
    turn_started(),
    user_msg("check pr"),
    ask_user_question_added(_QUESTIONS),
    ask_user_question(_QUESTIONS),
    {"release": 5},
    take_snapshot("context"),
]
