"""Enter answers the question a `--resume <id>` reopened, at the resumed session's callback."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.startup._open_question import ON_REQUEST, RESUMED, SAVED

env = {"VIBE_TYPING_GRACE_PERIOD_MS": "0", "VIBE_INPUT_GRACE_PERIOD_MS": "0"}
client_args = ("--resume", SAVED)
handshake = {"session/resume": RESUMED, "callback/result": {"accepted": True}}
on_request = ON_REQUEST
request_methods = {"callback/result"}
timeline: Timeline = ["\r"]

screen_excludes = ("│ Which color?", "User input required…")
