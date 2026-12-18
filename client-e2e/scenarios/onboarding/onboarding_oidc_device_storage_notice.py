"""OIDC device setup prints the macOS SSH file-store fallback notice on exit."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance

_NOTICE = (
    "macOS Keychain is not available over SSH: tokens are stored in "
    "~/.vibe/oidc_tokens.json (0600). Set VIBE_TOKEN_STORE=keyring to "
    "refuse this, or memory to keep them in memory only."
)

client_args = ("--setup",)
exit_after_last_step = True
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/submit-choices",
}
handshake = {
    "initialize": {"cliAuthMechanism": "oidc"},
    "setup/status": {"oidcEnabled": True, "allowMistralApiKeySetup": False},
    "setup/oidc-start": {"attemptId": "oidc-device-ssh", "flow": "device"},
    "setup/oidc-poll": {
        "status": "completed",
        "authorizationUrl": None,
        "verificationUri": "https://auth.mistral.ai/device",
        "userCode": "WDJB-MJHT",
        "expiresIn": 600,
        "cliAuthMechanism": "oidc",
        "storageNotice": _NOTICE,
    },
}
expected_actions: list = []
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # browser -> target
    "\r",  # Mistral AI -> device code completed
    advance(2000),  # success dwell ends -> submit-choices
]
exit_output_contains = (
    "Mistral sign-in saved.",
    "macOS Keychain is not available over SSH: tokens are stored in ~/.vibe/oidc_tokens.json (0600).",
)
