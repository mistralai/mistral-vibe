"""Eligible 401 on a stored Mistral API key opens OIDC recovery and signs in."""

from __future__ import annotations

from e2e.app_server.events import turn_failed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

handshake = {
    "setup/oidc-start": {"attemptId": "rec-1"},
    "setup/oidc-poll": {"status": "completed", "cliAuthMechanism": "oidc"},
}
request_methods = {"setup/oidc-start", "setup/oidc-poll", "telemetry/record"}

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    turn_failed(
        code="invalid_api_key",
        message="Invalid API key",
        oidc_recovery="stored_api_key",
    ),
    take_snapshot("prompt"),
    advance(400),
    "\r",
]

screen_contains = ("Signed in with your Mistral account. Send your message again.",)
screen_excludes = ("Mistral API key rejected",)
