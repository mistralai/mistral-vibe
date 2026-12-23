"""Pressing d on OIDC migration browser waiting screen switches to device code and completes."""

from __future__ import annotations

from e2e.app_server.scenario import Action, Timeline, advance, take_snapshot

_AUTHORIZATION_URL = "https://auth.mistral.ai/authorize?state=mig-1"
_VERIFICATION_URI = "https://auth.mistral.ai/device"
_USER_CODE = "MIGR-7483"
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
    "setup/oidc-start": [
        {"attemptId": "mig-browser-1"},
        {"attemptId": "mig-device-2", "flow": "device"},
    ],
    "setup/oidc-cancel": {},
    "setup/oidc-poll": [
        {"status": "waiting", "authorizationUrl": _AUTHORIZATION_URL},
        {
            "status": "completed",
            "authorizationUrl": None,
            "verificationUri": _VERIFICATION_URI,
            "userCode": _USER_CODE,
            "expiresIn": 600,
            "cliAuthMechanism": "oidc",
            "storedApiKeyRemoval": "removed",
        },
    ],
}
request_methods = {
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
    "telemetry/record",
}
expected_actions = [Action("open_url", _AUTHORIZATION_URL)]
timeline: Timeline = [advance(400), "\r", take_snapshot("browser_waiting"), "d"]
screen_contains = ("Switched to Mistral account sign-in (OIDC).",)
screen_excludes = ("Switch to Mistral account sign-in", "Sign-in cancelled")
