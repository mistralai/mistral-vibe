"""PAYG OIDC migration prompt renders non-deprecation copy."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance

handshake = {
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "api", "name": "PAYG", "title": "Pay-as-you-go"},
            "planOffer": None,
            "rateLimitAction": None,
            "offerOidcMigration": True,
        }
    }
}

timeline: Timeline = [advance(400)]

screen_contains = (
    "Switch to Mistral account sign-in",
    "Sign in with your Mistral account so we can deliver remote control",
)
screen_excludes = ("deprecated",)
