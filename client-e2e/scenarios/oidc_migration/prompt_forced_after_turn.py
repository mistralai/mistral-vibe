"""Forced OIDC migration deferred during an active turn opens once the turn ends with a 1200ms guard."""

from __future__ import annotations

from e2e.app_server.events import TURN_ID, turn_interrupted
from e2e.app_server.scenario import Timeline, advance

handshake = {
    "session/start": {
        "state": {"session": {"status": {"type": "running", "activeTurnId": TURN_ID}}}
    },
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "chat", "name": "INDIVIDUAL", "title": "Pro"},
            "planOffer": None,
            "rateLimitAction": None,
            "offerOidcMigration": True,
            "oidcMigrationMode": "forced",
        }
    },
}
on_request = {"turn/interrupt": [turn_interrupted()]}
request_methods = {"turn/interrupt", "setup/oidc-start", "telemetry/record"}

timeline: Timeline = ["\x1b", advance(400), "\r"]

screen_contains = (
    "Sign in with your Mistral account",
    "Legacy Vibe API keys are retiring",
)
