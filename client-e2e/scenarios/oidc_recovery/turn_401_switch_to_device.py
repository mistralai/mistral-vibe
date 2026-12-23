"""Pressing d on 401 OIDC recovery browser waiting screen switches to device code and completes."""

from __future__ import annotations

from e2e.app_server.events import turn_failed, turn_started, user_msg
from e2e.app_server.scenario import Action, Timeline, advance, take_snapshot

_AUTHORIZATION_URL = "https://auth.mistral.ai/authorize?state=rec-1"
_VERIFICATION_URI = "https://auth.mistral.ai/device"
_USER_CODE = "RECV-7483"
handshake = {
    "setup/oidc-start": [
        {"attemptId": "rec-browser-1"},
        {"attemptId": "rec-device-2", "flow": "device"},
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
timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    turn_failed(
        code="invalid_api_key",
        message="Invalid API key",
        oidc_recovery="stored_api_key",
    ),
    advance(400),
    "\r",
    take_snapshot("browser_waiting"),
    "d",
]
screen_contains = ("Signed in with your Mistral account. Send your message again.",)
screen_excludes = ("Mistral API key rejected", "Sign-in cancelled")
