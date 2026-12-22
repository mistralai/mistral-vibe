"""Dragging over wide, ZWJ and combining glyphs in a table cell copies whole glyphs."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "本語 ok \U0001f469\u200d\U0001f4bb cafe\u0301"

_PROMPT = "select part of a wide table cell"
_ANSWER = "\n".join([
    "| Feature | Behavior | Notes |",
    "| --- | --- | --- |",
    "| Table cells | 日本語 ok \U0001f469\u200d\U0001f4bb cafe\u0301 end | Neighboring content |",
])
_DRAG = "\x1b[<0;34;14M\x1b[<32;47;14M\x1b[<0;47;14m"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _DRAG,
]
