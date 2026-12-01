"""Answered questions split the turn like a steer and show open between the two `Worked for` groups."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question_effect,
    assistant_msg,
    bash,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.turn_details._turns import HANDSHAKE, at

handshake = HANDSHAKE

_QUESTION = "Which part of the repo should I focus on?"

timeline: Timeline = [
    "fix the flaky auth test\r",
    turn_started(),
    at(user_msg("fix the flaky auth test"), 1_787_593_260_000),
    assistant_msg("Let me look at the test first."),
    bash("pytest test_auth.py", "1 failed"),
    at(
        ask_user_question_effect(_QUESTION, "vibe/core", header="Focus"),
        1_787_593_270_000,
    ),
    bash("cat vibe/core/auth.py", "def login(): ..."),
    at(assistant_msg("Fixed in vibe/core."), 1_787_593_332_500),
    turn_completed(),
    take_snapshot(),
]

screen_contains = (
    "⏵ Worked for 10s · 1 message · 1 tool call",
    "⏷ Answered Focus → vibe/core",
    f"│ {_QUESTION}",
    "└ → vibe/core",
    "⏵ Worked for 1m 2s · 1 tool call",
)
screen_excludes = ("pytest test_auth.py",)
