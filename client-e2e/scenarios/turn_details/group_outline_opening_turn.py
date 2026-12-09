"""An outline click on a tool group that opens a `Worked for` turn lands the group header where a plain group's lands."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    bash,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, resize
from scenarios.turn_details._turns import HANDSHAKE

handshake = HANDSHAKE

_UP = "\x1b[<64;10;12M"
_DOWN = "\x1b[<65;10;12M"
# The group's `│` beside `line b3`, both the turn header and the group header scrolled out above.
_GROUP_OUTLINE = "\x1b[<0;3;9M\x1b[<0;3;9m"

at_top: Timeline = [
    resize(24, 80),
    "intro\r",
    turn_started(),
    user_msg("intro"),
    assistant_msg("\n\n".join(f"Intro {n}." for n in range(10))),
    turn_completed(),
    "go\r",
    turn_started(),
    user_msg("go"),
    *[bash(f"echo {n}", f"line a{n}\nline b{n}\nline c{n}") for n in range(4)],
    assistant_msg("Step thinking line."),
    bash("echo z", "z"),
    assistant_msg("Final answer."),
    turn_completed(),
    "\x0f",
    "more\r",
    turn_started(),
    user_msg("more"),
    assistant_msg("\n\n".join(f"Paragraph {n}." for n in range(20))),
    turn_completed(),
    *[_UP] * 40,
]

timeline: Timeline = [*at_top, *[_DOWN] * 17, _GROUP_OUTLINE]

screen_rows = {
    6: "⏷ Worked for <1s · 1 message · 5 tool calls",
    8: "│ ⏵ Ran 4 commands",
}
screen_excludes = ("line a3",)
