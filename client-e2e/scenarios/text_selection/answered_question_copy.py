"""Copying a folded answered question row leaves its fold marker out of the clipboard."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question_effect,
    assistant_msg,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

_QUESTION = "Which part of the repo should I focus on?"

# The answered row lands on SGR row 11; drag across it from the first column.
_SELECT = "\x1b[<0;1;11M\x1b[<32;120;11M\x1b[<0;120;11m"
expected_clipboard = f"Answered {_QUESTION} → vibe/core"

timeline: Timeline = [
    "where should I look\r",
    turn_started(),
    user_msg("where should I look"),
    ask_user_question_effect(_QUESTION, "vibe/core"),
    assistant_msg("Focusing on vibe/core."),
    turn_completed(),
    # Answered questions show open; fold this one first.
    "\x1b[<0;10;11M\x1b[<0;10;11m",
    _SELECT,
]
