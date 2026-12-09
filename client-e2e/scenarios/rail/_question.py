"""The rail setup with an `ask_user_question` box waiting in the input box's place."""

from __future__ import annotations

from e2e.app_server.events import ask_user_question, ask_user_question_added
from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import SETUP, handshake as _rail_handshake

QUESTION = "Which color scheme do you prefer?"

_QUESTIONS = [
    {"question": QUESTION, "options": [{"label": "Solarized"}, {"label": "Nord"}]}
]

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0", "VIBE_INPUT_GRACE_PERIOD_MS": "0"}
handshake = {**_rail_handshake, "callback/result": {"accepted": True}}

ASKED: Timeline = [
    *SETUP,
    ask_user_question_added(_QUESTIONS),
    ask_user_question(_QUESTIONS),
]
