"""`c` on an answer copies the text the conversation shows, without Markdown markers."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_CTRL_X = "\x18"

timeline: Timeline = [
    "fix it\r",
    turn_started(),
    user_msg("fix it"),
    assistant_msg("## Fix\n\nThe token **refreshes** before the retry."),
    turn_completed(),
    _CTRL_X,
    "c",
]
expected_clipboard = "Fix\n\nThe token refreshes before the retry."
