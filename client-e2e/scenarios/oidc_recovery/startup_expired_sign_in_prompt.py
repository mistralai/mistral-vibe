"""Startup expired CLI OIDC sign-in opens recovery immediately even on a non-Mistral model."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot

handshake = {
    "account/read": [
        {"account": {"status": "unavailable", "oidcRecovery": "expired_sign_in"}},
        {
            "account": {
                "status": "ready",
                "plan": {"kind": "chat", "name": "INDIVIDUAL", "title": "Pro"},
                "planOffer": None,
                "rateLimitAction": None,
            }
        },
    ],
    "setup/oidc-start": {"attemptId": "startup-rec-1"},
    "setup/oidc-poll": {"status": "completed", "cliAuthMechanism": "oidc"},
}
request_methods = {"setup/oidc-start", "setup/oidc-poll", "telemetry/record"}

timeline: Timeline = [take_snapshot("prompt"), advance(400), "\r"]

screen_contains = ("Signed in with your Mistral account.",)
screen_excludes = ("Mistral sign-in expired", "Send your message again.")
