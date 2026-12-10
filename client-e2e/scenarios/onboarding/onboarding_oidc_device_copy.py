"""OIDC device flow shows device-code copy on auth-method and Mistral AI target card."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

client_args = ("--setup",)
request_methods = {"setup/status"}
handshake = {"setup/status": {"oidcEnabled": True, "oidcFlow": "device"}}
expected_actions: list = []
screen_contains = (
    "Where do you sign in?",
    "Sign in to Mistral AI Studio with a code in any browser.",
)
screen_excludes = ("Launch browser", "Sign in with a device code")
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method (shows device-code copy)
    take_snapshot("auth_method"),
    "\r",  # auth method -> sign-in target (neutral heading, device-code Mistral card)
    take_snapshot("sign_in_target"),
]
