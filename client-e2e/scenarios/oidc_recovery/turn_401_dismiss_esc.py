"""Eligible 401 on an expired Mistral sign-in opens recovery and Esc dismisses it."""

from __future__ import annotations

from e2e.app_server.events import turn_failed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

timeline: Timeline = [
    "hello\r",
    turn_started(),
    user_msg("hello"),
    turn_failed(
        code="sign_in_expired",
        message="Your Mistral sign-in has expired. Run `vibe --setup` to sign in again, then retry.",
        oidc_recovery="expired_sign_in",
    ),
    take_snapshot("prompt"),
    advance(400),
    "\x1b",
]

screen_contains = ("Your Mistral sign-in has expired.",)
screen_excludes = ("Mistral sign-in expired", "Sign in with Mistral")
