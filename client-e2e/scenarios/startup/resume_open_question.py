"""`--resume <id>` on a turn left waiting on a question opens it again, the loader waiting on the user."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.startup._open_question import ON_REQUEST, RESUMED, SAVED

client_args = ("--resume", SAVED)
handshake = {"session/resume": RESUMED}
on_request = ON_REQUEST
timeline: Timeline = []

screen_contains = ("User input required…", "│ Which color?", "│   1. Red")
screen_excludes = ("Generating…",)
