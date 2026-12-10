"""A question the left session queued neither opens on the opened session nor holds its loader."""

from __future__ import annotations

from e2e.app_server.events import SESSION_ID, ask_user_question
from e2e.app_server.scenario import Timeline
from scenarios.sessions_page._left_callback import HANDSHAKE, switch_after

handshake = HANDSHAKE
_QUESTION = {
    "question": "Which color?",
    "options": [{"label": "Red", "description": "Warm"}],
}
timeline: Timeline = switch_after(ask_user_question([_QUESTION], session_id=SESSION_ID))

screen_contains = ("Generating…",)
screen_excludes = ("User input required…", "Which color?")
