"""Triple-clicking any row of a soft-wrapped paragraph selects the whole paragraph, and only it."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}

_PROMPT = "tell me about the fox"
_PARAGRAPH = " ".join(
    f"Sentence {index} says the quick brown fox jumps over the lazy dog."
    for index in range(1, 6)
)
_ANSWER = f"A short opening line.\n\n{_PARAGRAPH}\n\nA closing line stays out."
expected_clipboard = _PARAGRAPH


def _clicks(column: int, row: int, count: int) -> str:
    return f"\x1b[<0;{column};{row}M\x1b[<0;{column};{row}m" * count


timeline: Timeline = [
    f"{_PROMPT}\r",
    turn_started(),
    user_msg(_PROMPT),
    assistant_msg(_ANSWER),
    turn_completed(),
    _clicks(20, 14, 3),
    take_snapshot("selected"),
]
