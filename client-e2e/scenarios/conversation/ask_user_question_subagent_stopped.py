"""A subagent stopped before its question is answered closes the question with a notice."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question,
    child_session_updated,
    subagent,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}

_QUESTION = "Which module should I write first?"

screen_contains = ("Question closed: the subagent stopped before you answered",)
screen_excludes = (_QUESTION,)

timeline: Timeline = [
    "write the modules\r",
    turn_started(),
    user_msg("write the modules"),
    subagent("write the modules"),
    child_session_updated(status="blocked"),
    ask_user_question(
        [
            {
                "header": "Module",
                "question": _QUESTION,
                "options": [{"label": "Parser"}, {"label": "Lexer"}],
            }
        ],
        session_id="child-session",
    ),
    child_session_updated(status="idle"),
]
