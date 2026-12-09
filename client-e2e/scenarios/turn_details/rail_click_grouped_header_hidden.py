"""A click on the `Worked for` rail beside a grouped call, its header scrolled out, lands the header just above the pointer."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    bash,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, resize
from scenarios.turn_details._long import WHEEL_DOWN
from scenarios.turn_details._turns import HANDSHAKE

handshake = HANDSHAKE

_steps = []
for n in range(4):
    _steps += [
        assistant_msg(f"Step {n} thinking line."),
        bash(f"echo {n}a", f"{n}a"),
        bash(f"echo {n}b", f"{n}b"),
    ]

# The rail beside `Ran echo 2b`, the second call of a tool group inside the steps.
_RAIL = "\x1b[<0;1;12M\x1b[<0;1;12m"

timeline: Timeline = [
    resize(24, 80),
    "go\r",
    turn_started(),
    user_msg("go"),
    *_steps,
    assistant_msg("Final answer."),
    turn_completed(),
    "\x0f",
    "more\r",
    turn_started(),
    user_msg("more"),
    assistant_msg("\n\n".join(f"Paragraph {n}." for n in range(20))),
    turn_completed(),
    *["\x1b[<64;10;12M"] * 40,
    *[WHEEL_DOWN] * 11,
    _RAIL,
]

screen_rows = {10: "⏵ Worked for <1s · 4 messages · 8 tool calls"}
screen_excludes = ("Ran echo 2b",)
