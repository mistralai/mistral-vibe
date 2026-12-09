"""A saved session whose running turn waits on a question the server sends again on resume."""

from __future__ import annotations

from e2e.app_server.events import ask_user_question, ask_user_question_added, user_msg
from e2e.app_server.scenario import AppServerEvent

SAVED = "00000000-0000-4000-8000-000000000003"
_TURN = "saved-turn"
_QUESTIONS = [
    {
        "question": "Which color?",
        "options": [
            {"label": "Red", "description": "Warm"},
            {"label": "Blue", "description": "Cool"},
        ],
    }
]


def _history_entry(event: AppServerEvent) -> dict[str, object]:
    """Repoint a builder's entry at the resumed session's still running turn."""
    entry = event["params"]["entry"]
    entry["sessionId"] = SAVED
    entry["turnId"] = _TURN
    return entry


RESUMED = {
    "state": {
        "session": {"status": {"type": "running", "activeTurnId": _TURN}},
        "history": [
            _history_entry(user_msg("ask me a color", entry_id="saved-user")),
            _history_entry(ask_user_question_added(_QUESTIONS, session_id=SAVED)),
        ],
    }
}
# The server sends the left turn's open question right after the resume response.
ON_REQUEST = {"session/resume": [ask_user_question(_QUESTIONS, session_id=SAVED)]}
