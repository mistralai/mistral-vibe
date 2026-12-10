"""A callback the typing pause held in session 1 when its turn ended, then a switch to a running session."""

from __future__ import annotations

from e2e.app_server.events import turn_completed, turn_started, user_msg
from e2e.app_server.scenario import AppServerEvent, Timeline, advance
from scenarios.sessions_page._sessions import listed, session

HANDSHAKE = {
    **listed(session(1, "Current work"), session(3, "Running work")),
    "session/resume": {
        "state": {
            "session": {"status": {"type": "running", "activeTurnId": "turn-3"}},
            "history": [],
        }
    },
}


def switch_after(callback: AppServerEvent) -> Timeline:
    """Deliver `callback` right after a prompt, end the turn, open session 3, then let the typing pause end."""
    return [
        "go\r",
        turn_started(),
        user_msg("go"),
        callback,
        turn_completed(),
        "/sessions",
        "\r",
        "\x1b[B",
        "\r",
        advance(1000),
    ]
