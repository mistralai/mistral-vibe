"""An answer the server refuses as `callback_closed` drops the question instead of reopening it."""

from __future__ import annotations

from e2e.app_server.events import ask_user_question, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"VIBE_INPUT_GRACE_PERIOD_MS": "0", "VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {
    "callback/result": {
        "error": {
            "code": "callback_closed",
            "message": "Callback is closed: callback-ask_user_question",
        }
    }
}

_QUESTION = "Which module should I write first?"

request_methods = frozenset({"callback/result"})
screen_contains = ("Failed to answer question",)
screen_excludes = (_QUESTION,)

timeline: Timeline = [
    "write the modules\r",
    turn_started(),
    user_msg("write the modules"),
    ask_user_question([
        {
            "header": "Module",
            "question": _QUESTION,
            "options": [{"label": "Parser"}, {"label": "Lexer"}],
        }
    ]),
    "\r",
]
