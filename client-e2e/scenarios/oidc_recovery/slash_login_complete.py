"""Running `/login` inside an interactive session signs in via OIDC without quitting."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "setup/oidc-start": {"attemptId": "login-1"},
    "setup/oidc-poll": {"status": "completed", "cliAuthMechanism": "oidc"},
}
request_methods = {"setup/oidc-start", "setup/oidc-poll", "telemetry/record"}

timeline: Timeline = ["/login\r"]

screen_contains = ("Signed in with your Mistral account.",)
screen_excludes = ("Signing in with Mistral",)
