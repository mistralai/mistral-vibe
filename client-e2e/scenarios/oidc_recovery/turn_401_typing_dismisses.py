"""Typing while the 401 recovery prompt is open dismisses it and enters text in the composer."""

from __future__ import annotations

from e2e.app_server.events import turn_failed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

request_methods = {"telemetry/record"}

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    turn_failed(
        code="invalid_api_key",
        message="Invalid API key",
        oidc_recovery="stored_api_key",
    ),
    "follow up",
]

screen_contains = ("follow up",)
screen_excludes = ("Mistral API key rejected", "Sign in with Mistral")
