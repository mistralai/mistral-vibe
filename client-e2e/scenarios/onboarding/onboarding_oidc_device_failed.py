"""OIDC device flow renders error state with retry and back hints without opening a browser."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

client_args = ("--setup",)
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
}
_VERIFICATION_URI = "https://auth.mistral.ai/device"
_USER_CODE = "WDJB-MJHT"
handshake = {
    "setup/status": {"oidcEnabled": True},
    "setup/oidc-start": {"attemptId": "oidc-device-replay", "flow": "device"},
    "setup/oidc-cancel": {},
    "setup/oidc-poll": {
        "status": "failed",
        "authorizationUrl": None,
        "verificationUri": _VERIFICATION_URI,
        "userCode": _USER_CODE,
        "expiresIn": 600,
        "detail": "OIDC device code expired; retry sign-in",
    },
}
expected_actions: list = []
screen_contains = (
    "Sign in on another device",
    _VERIFICATION_URI,
    _USER_CODE,
    "OIDC device code expired; retry sign-in",
)
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # browser -> target
    "\r",  # Mistral AI -> device code failed
    take_snapshot("failed"),
]
