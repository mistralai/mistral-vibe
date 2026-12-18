"""`--resume <id>` on a running turn whose answer and end arrive while the client starts shows them once it is ready."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, user_msg
from e2e.app_server.scenario import Timeline

_SAVED = "00000000-0000-4000-8000-000000000003"
_TURN = "saved-turn"

_prompt = user_msg("finish the report", entry_id="saved-user")["params"]["entry"]
_prompt.update(sessionId=_SAVED, turnId=_TURN)
_completed = turn_completed(session_id=_SAVED)
_completed["params"]["turn"]["id"] = _TURN

handshake = {
    "session/resume": {
        "state": {
            "session": {"status": {"type": "running", "activeTurnId": _TURN}},
            "history": [_prompt],
        }
    }
}
# The server streams the turn on right after the resume response, before the client is ready.
on_request = {
    "session/resume": [
        assistant_msg("The report is done.", session_id=_SAVED),
        _completed,
    ]
}
client_args = ("--resume", _SAVED)
timeline: Timeline = []

screen_contains = (
    "finish the report",
    "The report is done.",
    "Resumed session 00000003",
)
screen_excludes = ("Esc/Ctrl+C to interrupt",)
