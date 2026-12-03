"""Rows a hard break opens copy without a list item's indent; quote rows copy alike, the bar being chrome (VIBE-5828)."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

_PROMPT = "show a list and a quote"
_ANSWER = "- **Title**  \n  second line\n\n> quoted one  \n> quoted two"
# The answer settles on SGR rows 11-15; drag from the list item to the end of the quote.
_SELECT = "\x1b[<0;1;11M\x1b[<32;119;15M\x1b[<0;119;15m"
expected_clipboard = "• Title\nsecond line\n\nquoted one\nquoted two"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _SELECT,
]
