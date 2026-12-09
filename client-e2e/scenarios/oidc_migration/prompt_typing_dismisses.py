"""Typing while the OIDC migration prompt is open dismisses it and submits the prompt to the composer."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

handshake = {
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "chat", "name": "INDIVIDUAL", "title": "Pro"},
            "planOffer": None,
            "rateLimitAction": None,
            "offerOidcMigration": True,
        }
    }
}
request_methods = {
    "workspace/prompt/prepare",
    "session/turn/enqueue",
    "setup/oidc-start",
    "telemetry/record",
}

timeline: Timeline = [
    "fix the failing test\r",
    turn_started(),
    user_msg("fix the failing test"),
    assistant_msg("Checking the failing test."),
    turn_completed(),
]

screen_contains = ("fix the failing test",)
screen_excludes = (
    "Switch to Mistral account sign-in",
    "Switching to Mistral account sign-in",
)
