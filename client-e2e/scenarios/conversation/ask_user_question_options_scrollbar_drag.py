"""Dragging the `ask_user_question` options' scrollbar scrolls the options."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question,
    ask_user_question_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}

_QUESTION = [
    {
        "question": "Which database should we use?",
        "options": [
            {"label": f"Database choice {index:02d}"} for index in range(1, 41)
        ],
    }
]

_PRESS = "\x1b[<0;119;18M"
_DRAG = "\x1b[<32;119;40M"
_RELEASE = "\x1b[<0;119;40m"

timeline: Timeline = [
    "plan the migration\r",
    turn_started(),
    user_msg("plan the migration"),
    ask_user_question_added(_QUESTION),
    ask_user_question(_QUESTION),
    {"release": 5},
    _PRESS,
    _DRAG,
    _RELEASE,
]
screen_contains = ("Database choice 40",)
screen_excludes = ("Database choice 05",)
