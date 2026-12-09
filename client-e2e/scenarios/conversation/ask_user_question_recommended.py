"""A recommended `ask_user_question` option renders its accented `(Recommended)` tag."""

from __future__ import annotations

from e2e.app_server.events import (
    ask_user_question,
    ask_user_question_added,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {"callback/result": {"accepted": True}}

_DOWN = "\x1b[B"

_QUESTIONS = [
    {
        "question": "Which database should we use for this project?",
        "options": [
            {
                "label": "PostgreSQL",
                "description": "Relational database",
                "recommended": True,
            },
            {"label": "MongoDB", "description": "Document database"},
            {"label": "Redis", "description": "In-memory store"},
        ],
    }
]

timeline: Timeline = [
    "which db\r",
    turn_started(),
    user_msg("which db"),
    ask_user_question_added(_QUESTIONS),
    ask_user_question(_QUESTIONS),
    {"release": 5},
    # Move focus to option 2 so option 1 shows the unfocused accented tag clearly.
    _DOWN,
    take_snapshot(),
]

screen_contains = ("PostgreSQL (Recommended) - Relational database", "2. MongoDB")
