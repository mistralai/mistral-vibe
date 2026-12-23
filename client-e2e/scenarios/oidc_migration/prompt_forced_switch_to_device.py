"""Pressing d on forced OIDC migration browser waiting screen switches to device code."""

from __future__ import annotations

from e2e.app_server.scenario import Action, Timeline, advance

_AUTHORIZATION_URL = "https://auth.mistral.ai/authorize?state=forced-1"
_VERIFICATION_URI = "https://auth.mistral.ai/device"
_USER_CODE = "FORC-7483"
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
        {"attemptId": "forced-browser-1"},
        {"attemptId": "forced-device-2", "flow": "device"},
    ],
    "setup/oidc-cancel": {},
    "setup/oidc-poll": [
        {"status": "waiting", "authorizationUrl": _AUTHORIZATION_URL},
        {
            "status": "waiting",
            "authorizationUrl": None,
            "verificationUri": _VERIFICATION_URI,
            "userCode": _USER_CODE,
            "expiresIn": 600,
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
timeline: Timeline = [advance(400), "\r", "d"]
screen_contains = (
    "Switching to Mistral account sign-in",
    _VERIFICATION_URI,
    _USER_CODE,
)
screen_excludes = ("d use device code", "Sign-in cancelled")
