"""`--setup` with device flow highlights device-code option and lets browser override to target."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

client_args = ("--setup",)
request_methods = {"setup/status"}
handshake = {"setup/status": {"oidcEnabled": True, "oidcFlow": "device"}}
expected_actions: list = []
screen_contains = (
    "Launch browser",
    "Where do you sign in?",
    "Sign in to Mistral AI Studio.",
)
screen_excludes = ("Sign in with a device code",)
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method (3 options, device code highlighted & Recommended)
    take_snapshot("auth_method"),
    "\x1b[A\r",  # Up to Launch browser -> sign-in target (browser copy)
    take_snapshot("sign_in_target"),
]
