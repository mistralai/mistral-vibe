"""Forced OIDC migration blocks Esc and typing bypass, retries on failure, and completes."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot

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
    "setup/oidc-start": [{"attemptId": "mig-forced-1"}, {"attemptId": "mig-forced-2"}],
    "setup/oidc-poll": [
        {
            "status": "failed",
            "detail": "Sign-in was denied",
            "errorType": "oidc_error",
            "errorReason": "access_denied",
        },
        {
            "status": "completed",
            "cliAuthMechanism": "oidc",
            "storedApiKeyRemoval": "removed",
        },
    ],
}
request_methods = {"setup/oidc-start", "setup/oidc-poll", "telemetry/record"}

timeline: Timeline = [
    take_snapshot("forced_prompt"),
    "hello",
    advance(400),
    "\x1b",
    "\r",
    take_snapshot("forced_retry"),
    "\r",
]

screen_contains = ("Switched to Mistral account sign-in (OIDC).",)
screen_excludes = (
    "Legacy Vibe API keys are retiring",
    "Sign in with your Mistral account",
)
