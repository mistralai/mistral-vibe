"""OIDC browser start falls back to device code with fallbackReason on poll."""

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
_VERIFICATION_URI_COMPLETE = f"{_VERIFICATION_URI}?user_code={_USER_CODE}"
handshake = {
    "setup/status": {"oidcEnabled": True},
    "setup/oidc-start": {"attemptId": "oidc-fallback-replay"},
    "setup/oidc-cancel": {},
    "setup/oidc-poll": {
        "status": "waiting",
        "authorizationUrl": None,
        "verificationUri": _VERIFICATION_URI,
        "verificationUriComplete": _VERIFICATION_URI_COMPLETE,
        "userCode": _USER_CODE,
        "expiresIn": 600,
        "fallbackReason": "callback_bind_error",
    },
}
expected_actions: list = []
screen_contains = (
    "Sign in on another device",
    "Local callback port unavailable",
    _VERIFICATION_URI,
    _USER_CODE,
)
screen_excludes = ("Launch browser", "Open browser")
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # browser -> target
    "\r",  # Mistral AI -> browser start falls back to device code
    take_snapshot("fallback_waiting"),
]
