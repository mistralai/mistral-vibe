"""Recalling a sent literal mode-prefixed message reloads it as a prompt, not a command."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_UP = "\x1b[A"

timeline: Timeline = [
    " /help",
    "\r",
    turn_started(),
    user_msg(" /help"),
    assistant_msg("So was that."),
    turn_completed(),
    _UP,
]

screen_contains = (">  /help",)
