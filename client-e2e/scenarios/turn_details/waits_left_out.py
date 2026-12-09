"""`Worked for` leaves out the time the session was stopped and the wait for the user's answer."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question_effect,
    assistant_msg,
    bash,
    resumed_checkpoint,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline
from scenarios.turn_details._turns import HANDSHAKE, at

handshake = HANDSHAKE

_PROMPT_MS = 1_787_593_260_000
_HOUR_MS = 3_600_000

timeline: Timeline = [
    "fix the flaky auth test\r",
    turn_started(),
    at(user_msg("fix the flaky auth test"), _PROMPT_MS),
    assistant_msg("Let me look at the test first."),
    at(
        bash("pytest test_auth.py", "1 failed"), _PROMPT_MS + 1_000, _PROMPT_MS + 61_000
    ),
    at(resumed_checkpoint(), _PROMPT_MS + 15 * _HOUR_MS),
    at(
        ask_user_question_effect(
            "Which part of the repo should I focus on?", "vibe/core", header="Focus"
        ),
        _PROMPT_MS + 15 * _HOUR_MS + 9_000,
        _PROMPT_MS + 21 * _HOUR_MS,
    ),
    bash("cat vibe/core/auth.py", "def login(): ..."),
    at(assistant_msg("Fixed in vibe/core."), _PROMPT_MS + 21 * _HOUR_MS + 42_000),
    turn_completed(),
]

screen_contains = (
    "⏵ Worked for 1m 10s · 1 message · 1 tool call",
    "⏷ Answered Focus → vibe/core",
    "⏵ Worked for 42s · 1 tool call",
)
screen_excludes = ("Worked for 15h", "Worked for 6h")
