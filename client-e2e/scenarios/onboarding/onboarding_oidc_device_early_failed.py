"""OIDC device flow early startup error stays on device chrome instead of browser chrome."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

client_args = ("--setup",)
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
}
handshake = {
    "setup/status": {"oidcEnabled": True},
    "setup/oidc-start": {"attemptId": "oidc-device-early-fail", "flow": "device"},
    "setup/oidc-cancel": {},
    "setup/oidc-poll": {
        "status": "failed",
        "authorizationUrl": None,
        "detail": "OIDC issuer does not support the device authorization flow",
    },
}
expected_actions: list = []
screen_contains = (
    "Sign in on another device",
    "OIDC issuer does not support the device authorization flow",
)
screen_excludes = ("Launch browser", "Open browser")
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # browser -> target
    "\r",  # Mistral AI -> early device failure
    take_snapshot("early_failed"),
]
