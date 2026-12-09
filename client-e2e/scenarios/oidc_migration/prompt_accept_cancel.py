"""Cancelling an in-flight OIDC migration device flow keeps the existing API key."""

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
        }
    },
    "setup/oidc-start": {"attemptId": "mig-2", "flow": "device"},
    "setup/oidc-poll": {
        "status": "waiting",
        "verificationUri": "https://auth.mistral.ai/device",
        "userCode": "ABCD-1234",
        "expiresIn": 600,
    },
    "setup/oidc-cancel": {},
}
request_methods = {"setup/oidc-start", "setup/oidc-poll", "setup/oidc-cancel"}

timeline: Timeline = [advance(400), "\r", take_snapshot("device_waiting"), "\x1b"]

screen_contains = ("Sign-in cancelled. Continuing with your existing API key.",)
screen_excludes = ("Switching to Mistral account sign-in",)
