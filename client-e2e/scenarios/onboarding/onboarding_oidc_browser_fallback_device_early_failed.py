"""OIDC browser callback fallback that fails before device code stays on device chrome."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

client_args = ("--setup",)
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
}
_DETAIL = (
    "Port 8766 for the local sign-in callback is already in use; "
    "close the program using it and try again; "
    "device sign-in also failed: invalid_client"
)
handshake = {
    "setup/status": {"oidcEnabled": True},
    "setup/oidc-start": {"attemptId": "oidc-fallback-early-fail"},
    "setup/oidc-cancel": {},
    "setup/oidc-poll": {
        "status": "failed",
        "authorizationUrl": None,
        "fallbackReason": "callback_bind_error",
        "detail": _DETAIL,
    },
}
expected_actions: list = []
screen_contains = (
    "Sign in on another device",
    "Device sign-in could not start",
    "Port 8766",
    "device sign-in also failed",
)
screen_excludes = ("Launch browser", "Open browser")
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # browser -> target
    "\r",  # Mistral AI -> fallback device early failure
    take_snapshot("early_failed"),
]
