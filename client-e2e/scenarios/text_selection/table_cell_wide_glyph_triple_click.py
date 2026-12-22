"""Triple-clicking half a wide glyph in a table cell copies the exact cell text."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "日本語 ok \U0001f469\u200d\U0001f4bb cafe\u0301 終"

_PROMPT = "select a wide table cell"
_ANSWER = "\n".join([
    "| Feature | Behavior | Notes |",
    "| --- | --- | --- |",
    "| Table cells | 日本語 ok \U0001f469\u200d\U0001f4bb cafe\u0301 終 | Neighboring content |",
])
_CLICK = "\x1b[<0;49;14M\x1b[<0;49;14m"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _CLICK * 3,
]
