"""A multi-question `ask_user_question` result shows open on one aligned row per answer and folds to its count."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_questions_effect,
    assistant_msg,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

_ANSWERED = [
    (
        "Answered row",
        "How should an ask_user_question row look after you answer it? Today it prints "
        "the full question text, followed by the answer.",
        "Header + answer",
        False,
    ),
    (
        "Pending row",
        "Should the pending row also use the short header?",
        "Yes, use the header",
        False,
    ),
    ("", "How far should I take the change?", "Only the answered row for now", True),
]

screen_contains = (
    "⏷ Answered 3 questions",
    "│ Answered row                      → Header + answer",
    "│ Pending row                       → Yes, use the header",
    "└ How far should I take the change? → Only the answered row for now",
)
screen_excludes = ("Today it prints",)

timeline: Timeline = [
    "ask me\r",
    turn_started(),
    user_msg("ask me"),
    ask_user_questions_effect(_ANSWERED),
    assistant_msg("Thanks."),
    turn_completed(),
    take_snapshot("open"),
    "\x1b[<0;10;11M\x1b[<0;10;11m",
    take_snapshot("folded"),
    "\x1b[<0;10;11M\x1b[<0;10;11m",
]
