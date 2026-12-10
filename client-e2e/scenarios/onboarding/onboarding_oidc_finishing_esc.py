"""Pressing Esc during OIDC token exchange ("Finishing setup...") stays on the sign-in screen without cancelling."""

from __future__ import annotations

from e2e.app_server.scenario import Action, Timeline

client_args = ("--setup",)
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
    "setup/store-credential",
    "setup/submit-choices",
}
_AUTHORIZATION_URL = "https://auth.mistral.ai/authorize?state=replay"
handshake = {
    "setup/status": {"oidcEnabled": True},
    "setup/oidc-start": {"attemptId": "oidc-replay"},
    "setup/oidc-poll": {"authorizationUrl": _AUTHORIZATION_URL, "status": "exchanging"},
}
expected_actions = [Action("open_url", _AUTHORIZATION_URL)]
screen_contains = ("Finishing setup...", "Ctrl+C quit")
screen_excludes = ("Enter API key", "Choose where to sign in")
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # auth method -> target
    "\r",  # target -> browser sign-in (polls "exchanging")
    "\x1b",  # Esc during "Finishing setup..." must not back out or cancel
]
