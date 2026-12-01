"""A question folded by a click stays folded through Ctrl+O expanding and collapsing everything."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question_effect,
    assistant_msg,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_QUESTION = "Which part of the repo should I focus on?"

screen_contains = ("⏵ Answered Focus → vibe/core",)
screen_excludes = (_QUESTION,)

timeline: Timeline = [
    "where should I look\r",
    turn_started(),
    user_msg("where should I look"),
    ask_user_question_effect(_QUESTION, "vibe/core", header="Focus"),
    assistant_msg("Focusing on vibe/core."),
    turn_completed(),
    "\x1b[<0;10;11M\x1b[<0;10;11m",
    "\x0f",
    "\x0f",
]
