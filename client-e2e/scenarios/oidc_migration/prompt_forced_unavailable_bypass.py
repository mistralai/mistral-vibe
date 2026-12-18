"""Two consecutive unavailable OIDC failures in forced mode let the session continue on the API key."""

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
            "oidcMigrationMode": "forced",
        }
    },
    "setup/oidc-start": [
        {"attemptId": "mig-unavail-1"},
        {"attemptId": "mig-unavail-2"},
    ],
    "setup/oidc-poll": [
        {
            "status": "failed",
            "detail": "IdP unreachable",
            "errorType": "unexpected_error",
            "errorReason": "network_error",
        },
        {
            "status": "failed",
            "detail": "IdP 503",
            "errorType": "unexpected_error",
            "errorReason": "provider_error",
        },
    ],
}
request_methods = {"setup/oidc-start", "setup/oidc-poll", "telemetry/record"}

timeline: Timeline = [advance(400), "\r", "\r"]

screen_contains = (
    "Mistral account sign-in is currently unavailable",
    "Continuing this session with your existing API key",
)
screen_excludes = (
    "Legacy Vibe API keys are retiring",
    "Sign in with your Mistral account",
)
