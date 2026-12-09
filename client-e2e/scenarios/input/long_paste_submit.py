"""A collapsed long paste is atomic, submitted in full, and stays collapsed once sent.

The paste ends with a newline, as editor copies do, and closes the message, so the
submit trim cuts it: the sent message must still show the composer's placeholder.
"""

from __future__ import annotations

from e2e.app_server.events import paste
from e2e.app_server.scenario import Timeline
from scenarios.input._long_paste import HANDSHAKE, PASTE, sent_turn

_BACKSPACE = "\x7f"

request_methods = ("workspace/prompt/prepare",)
handshake = HANDSHAKE

screen_contains = ("> summarize [Pasted 74 characters]", "Twelve rows.")
screen_excludes = ("row 5",)

# One Backspace after the placeholder removes it whole; the second paste then submits.
timeline: Timeline = [paste(PASTE), _BACKSPACE, *sent_turn()]
