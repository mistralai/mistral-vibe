"""`--setup` with only console_base_url set: *Other* is preselected and prefilled, *Mistral AI* asks first."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

client_args = ("--setup",)
exit_after_last_step = True
# The server derives the sign-in URLs from consoleBaseUrl when the config sets no browser-auth URL.
handshake = {
    "setup/status": {
        "provider": {
            "name": "mistral",
            "apiBase": "https://api.mistral.ai/v1",
            "apiKeyEnvVar": "MISTRAL_API_KEY",
            "browserAuthBaseUrl": "https://console.acme.internal",
            "browserAuthApiBaseUrl": "https://console.acme.internal/api",
            "browserAuthAllowOriginRewrite": False,
        },
        "consoleBaseUrl": "https://console.acme.internal",
        "signInUrlsDerived": True,
        "vibeBaseUrl": "https://chat.mistral.ai",
        "activeModel": "mistral-medium-3.5",
        "theme": "ansi-dark",
        "supportsBrowserSignIn": True,
        "hasApiKey": False,
    }
}
request_methods = {"setup/status", "setup/store-credential", "setup/submit-choices"}

timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",
    take_snapshot(),  # auth: Launch browser -> sign-in target, *Other* preselected
    "\r",
    take_snapshot(),  # target: Other -> custom domain, prefilled with the console
    "\x1b",  # back to the sign-in target
    "\x1b[A\r",
    take_snapshot(),  # target: Mistral AI -> the replace warning, no sign-in yet
    "\r",  # confirm: start the replayed sign-in on the Mistral defaults
    "m",  # switch to the API key screen, cancelling the sign-in
    "test-key-123",  # the masked card fills and validates
    "\r",  # submit: the Mistral defaults land through submit-choices, then exit
]
