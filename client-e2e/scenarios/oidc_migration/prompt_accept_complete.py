"""Accepting OIDC migration completes sign-in with removeStoredApiKey and rebinds."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance

handshake = {
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "chat", "name": "INDIVIDUAL", "title": "Pro"},
            "planOffer": None,
            "rateLimitAction": None,
            "offerOidcMigration": True,
        }
    },
    "setup/oidc-start": {"attemptId": "mig-1"},
    "setup/oidc-poll": {
        "status": "completed",
        "cliAuthMechanism": "oidc",
        "storedApiKeyRemoval": "removed",
    },
}
request_methods = {"setup/oidc-start", "setup/oidc-poll"}

timeline: Timeline = [advance(400), "\r"]

screen_contains = ("Switched to Mistral account sign-in (OIDC).",)
screen_excludes = ("Switch to Mistral account sign-in",)
