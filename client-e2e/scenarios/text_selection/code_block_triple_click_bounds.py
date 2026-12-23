"""Triple-clicking the paragraph right under a code block copies the paragraph alone."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "After the block."

_PROMPT = "show a block between paragraphs"
_ANSWER = "Before the block.\n\n```\nline one\nline two\n```\n\nAfter the block."
# On `After`, the paragraph under the block's bottom rule.
_CLICK = "\x1b[<0;5;18M\x1b[<0;5;18m"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _CLICK * 3,
]
