"""A long expanded `Worked for` group above a long answer, scrolled back to the top."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    bash,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, resize

WHEEL_DOWN = "\x1b[<65;10;12M"
HEADER = "⏵ Worked for <1s · 8 messages · 8 tool calls"


def long_turns() -> Timeline:
    """Eight steps under an expanded `Worked for` header, then a 20-paragraph turn that keeps the view scrollable once it folds."""
    steps = []
    for n in range(8):
        steps += [assistant_msg(f"Step {n} thinking line."), bash(f"echo {n}", f"{n}")]
    return [
        resize(24, 80),
        "go\r",
        turn_started(),
        user_msg("go"),
        *steps,
        assistant_msg("Final answer."),
        turn_completed(),
        "\x1b[<0;5;11M\x1b[<0;5;11m",
        "more\r",
        turn_started(),
        user_msg("more"),
        assistant_msg("\n\n".join(f"Paragraph {n}." for n in range(20))),
        turn_completed(),
        *["\x1b[<64;10;12M"] * 10,
    ]
