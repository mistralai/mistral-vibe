"""Opening a session whose turn waits on a question shows it, the loader waiting on the user."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.sessions_page._sessions import listed, session
from scenarios.startup._open_question import ON_REQUEST, RESUMED

# The keys that open the session must not hold the question back.
env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0"}
handshake = {
    **listed(session(1, "Current work"), session(3, "Color question")),
    "session/resume": RESUMED,
}
on_request = ON_REQUEST
timeline: Timeline = ["/sessions", "\r", "\x1b[B", "\r"]

screen_contains = ("User input required…", "│ Which color?")
screen_excludes = ("Generating…",)
