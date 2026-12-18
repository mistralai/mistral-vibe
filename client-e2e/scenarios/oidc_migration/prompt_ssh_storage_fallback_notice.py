"""OIDC sign-in completion renders the macOS SSH file-store fallback notice in the TUI."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance

_NOTICE = (
    "macOS Keychain is not available over SSH: tokens are stored in "
    "~/.vibe/oidc_tokens.json (0600). Set VIBE_TOKEN_STORE=keyring to "
    "refuse this, or memory to keep them in memory only."
)

handshake = {
    "account/read": {
        "account": {
            "status": "ready",
            "plan": {"kind": "api", "name": "PAYG", "title": "Pay-as-you-go"},
            "planOffer": None,
            "rateLimitAction": None,
            "offerOidcMigration": True,
        }
    },
    "setup/oidc-start": {"attemptId": "mig-ssh-1"},
    "setup/oidc-poll": {
        "status": "completed",
        "cliAuthMechanism": "oidc",
        "storageNotice": _NOTICE,
    },
}
request_methods = {"setup/oidc-start", "setup/oidc-poll"}

timeline: Timeline = [advance(400), "\r"]

screen_contains = (
    "Switched to Mistral account sign-in (OIDC).",
    "macOS Keychain is not available over SSH: tokens are stored in ~/.vibe/oidc_tokens.json (0600).",
    "VIBE_TOKEN_STORE=keyring to refuse this, or memory to keep them in memory only.",
)
