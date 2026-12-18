"""Selecting Option 1 on stored_api_key recovery opens the inline Mistral API key prompt."""

from __future__ import annotations

from e2e.app_server.events import turn_failed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    turn_failed(
        code="invalid_api_key",
        message="Invalid API key",
        oidc_recovery="stored_api_key",
    ),
    advance(400),
    "\x1b[B",
    "\r",
]

screen_contains = ("Mistral requires MISTRAL_API_KEY",)
screen_excludes = ("Mistral API key rejected",)
