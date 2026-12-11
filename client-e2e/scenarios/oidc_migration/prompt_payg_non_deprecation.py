"""PAYG OIDC migration shows non-deprecation copy and preserves shell MISTRAL_API_KEY."""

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
    },
    "setup/oidc-start": {"attemptId": "mig-payg-1"},
    "setup/oidc-poll": {
        "status": "completed",
        "cliAuthMechanism": "oidc",
        "shellApiKeyPreserved": True,
    },
}
request_methods = {"setup/oidc-start", "setup/oidc-poll"}

timeline: Timeline = [advance(400), "\r"]

screen_contains = (
    "Switched to Mistral account sign-in (OIDC).",
    "Your shell MISTRAL_API_KEY was left untouched for other tools.",
)
screen_excludes = (
    "Switch to Mistral account sign-in",
    "Personal Vibe API keys are being deprecated.",
)
