"""A drag over a question tab's label selects it without opening the tab; a click on the selection only clears it, and the next click opens the tab."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question,
    ask_user_question_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, advance, take_snapshot

env = {
    "VIBE_INPUT_GRACE_PERIOD_MS": "0",
    "VIBE_TYPING_GRACE_PERIOD_MS": "0",
    "SSH_TTY": "/dev/pts/0",
}
handshake = {"callback/result": {"accepted": True}}

_QUESTIONS = [
    {
        "header": "Database",
        "question": "Which database?",
        "options": [{"label": "PostgreSQL"}, {"label": "MongoDB"}],
    },
    {
        "header": "Authentication",
        "question": "Which login flow?",
        "options": [{"label": "OAuth"}, {"label": "Password"}],
    },
]

# The "Authentication" tab label starts at column 16 of row 30.
# A drag stops before the cell under the pointer, so it ends one cell past the text it selects.
_DRAG = "\x1b[<0;16;30M\x1b[<32;20;30M\x1b[<32;24;30M\x1b[<0;24;30m"
_CLICK = "\x1b[<0;18;30M\x1b[<0;18;30m"

expected_clipboard = "Authenti"
screen_contains = ("Which login flow?",)

timeline: Timeline = [
    "set up\r",
    turn_started(),
    user_msg("set up"),
    ask_user_question_added(_QUESTIONS),
    ask_user_question(_QUESTIONS),
    {"release": 5},
    _DRAG,
    take_snapshot(),
    _CLICK,
    # Past the double-click window: a quick second click would select the word instead.
    advance(600),
    _CLICK,
]
