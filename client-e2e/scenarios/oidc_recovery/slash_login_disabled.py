"""Running `/login` when OIDC is unavailable shows a clear non-crashing message."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "setup/oidc-start": {
        "error": {
            "code": "invalid_params",
            "message": "In-app `/login` requires Mistral account sign-in (OIDC), which is unavailable for the configured issuer (set `VIBE_CLI_OIDC_CLIENT_ID` or unset `VIBE_CLI_OIDC_ISSUER`). Run `vibe --setup` to configure authentication.",
        }
    }
}
request_methods = {"setup/oidc-start", "telemetry/record"}

timeline: Timeline = ["/login\r"]

screen_contains = ("VIBE_CLI_OIDC_CLIENT_ID", "vibe --setup")
screen_excludes = ("Signing in with Mistral", "invalid_params")
