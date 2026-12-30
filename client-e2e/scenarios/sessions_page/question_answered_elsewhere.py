"""A question answered from another client turns the session's `/sessions` row back to working."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question,
    ask_user_question_added,
    ask_user_question_answered,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}

_QUESTION = "Which database should we use?"
_QUESTIONS = [
    {"question": _QUESTION, "options": [{"label": "PostgreSQL"}, {"label": "SQLite"}]}
]

timeline: Timeline = [
    "pick a db\r",
    turn_started(),
    user_msg("pick a db"),
    ask_user_question_added(_QUESTIONS),
    ask_user_question(_QUESTIONS),
    ask_user_question_answered([
        {"question": _QUESTION, "answer": "SQLite", "isOther": False}
    ]),
    {"release": 3},
    "/sessions",
    "\r",
    # The question opens while the page shows, then another client answers it.
    {"release": 3},
]

screen_contains = ("◉ Untitled session",)
screen_excludes = ("◎ Untitled session",)
