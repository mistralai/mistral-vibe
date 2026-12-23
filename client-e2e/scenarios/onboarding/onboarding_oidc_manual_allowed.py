"""Persisted API-key users can submit an API key even when OIDC flag is enabled."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

client_args = ("--setup",)
exit_after_last_step = True
handshake = {
    "initialize": {"cliAuthMechanism": "api_key"},
    "setup/status": {
        "oidcEnabled": True,
        "allowMistralApiKeySetup": True,
        "provider": {"allowMistralApiKeySetup": True},
    },
    "setup/store-credential": {"outcome": "completed", "cliAuthMechanism": "api_key"},
}
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
    "setup/store-credential",
    "setup/submit-choices",
}
expected_actions = []
screen_excludes = ("OIDC mode requires browser sign-in",)
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\x1b[B",  # highlight atom-one-dark; the loaded VIBE_THEME is ansi-dark
    "\r",  # theme -> auth method
    "\x1b[B\x1b[B\r",  # auth: Use an API key -> api key screen
    "test-key-123",  # the masked card fills and validates
    "\r",  # submit: allowed by allowMistralApiKeySetup=true -> store-credential + submit-choices
]
