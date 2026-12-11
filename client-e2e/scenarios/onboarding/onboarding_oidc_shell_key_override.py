"""`--setup` with OIDC active clarifies OIDC precedence over shell MISTRAL_API_KEY."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

client_args = ("--setup",)
handshake = {
    "setup/status": {
        "provider": {
            "name": "mistral",
            "apiBase": "https://api.mistral.ai/v1",
            "apiKeyEnvVar": "MISTRAL_API_KEY",
            "browserAuthBaseUrl": "https://console.mistral.ai",
            "browserAuthApiBaseUrl": "https://console.mistral.ai/api",
            "browserAuthAllowOriginRewrite": False,
        },
        "consoleBaseUrl": "https://console.mistral.ai",
        "vibeBaseUrl": "https://chat.mistral.ai",
        "activeModel": "mistral-medium-3.5",
        "theme": "ansi-dark",
        "supportsBrowserSignIn": True,
        "hasApiKey": True,
        "oidcEnabled": True,
        "activeCredentialSource": "process_env",
    }
}
request_methods = {"setup/status"}
screen_contains = (
    "MISTRAL_API_KEY is set in your shell.",
    "OIDC in Vibe without changing MISTRAL_API_KEY.",
    'If you choose "Use an',
    "the shell value still overrides it until you unset it.",
)
screen_excludes = ("overrides the key saved by setup",)

timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method: clarifies OIDC precedence over shell key
]
