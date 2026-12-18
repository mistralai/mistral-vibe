"""A mode character typed at the very first character opens its mode keeping the text, filtered as if typed in order; after a whitespace it stays message text."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

request_methods = {"workspace/prompt/prepare", "telemetry/record"}

timeline: Timeline = [
    # After a whitespace, / stays literal message text.
    " /help",
    "\r",
    turn_started(),
    user_msg(" /help"),
    assistant_msg("So was that."),
    turn_completed(),
    # At the first character, / opens slash mode, keeping and filtering the text.
    "config",
    "\x01/\t",
]

screen_contains = ("/ config",)
