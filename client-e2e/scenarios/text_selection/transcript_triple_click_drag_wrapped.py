"""A triple click held and dragged up selects whole wrapped lines, from the line it reaches to the clicked one."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

_PROMPT = "tell me about the fox"
_PARAGRAPH = " ".join(
    f"Sentence {index} says the quick brown fox jumps over the lazy dog."
    for index in range(1, 6)
)
_ANSWER = f"A short opening line.\n\n{_PARAGRAPH}\n\nA closing line stays out."
expected_clipboard = f"A short opening line.\n\n{_PARAGRAPH}"

_CLICK = "\x1b[<0;20;14M\x1b[<0;20;14m"
# The third press, on the paragraph's middle row, is held and dragged up to the opening line.
_DRAG_UP = "\x1b[<0;20;14M\x1b[<32;20;11M\x1b[<0;20;11m"

timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _CLICK * 2,
    _DRAG_UP,
]
