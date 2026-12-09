"""A click on an open tool group's outline with its header scrolled out folds the group and lands the header just above the pointer."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    bash,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline, resize

_UP = "\x1b[<64;10;12M"
_DOWN = "\x1b[<65;10;12M"
# The group's `│` beside the fifth call's output, its header far above the viewport.
_GROUP_OUTLINE = "\x1b[<0;1;12M\x1b[<0;1;12m"

at_top: Timeline = [
    resize(24, 80),
    "go\r",
    turn_started(),
    user_msg("go"),
    *[bash(f"echo {n}", f"line a{n}\nline b{n}\nline c{n}") for n in range(6)],
    assistant_msg("Done."),
    turn_completed(),
    "\x0f",
    "more\r",
    turn_started(),
    user_msg("more"),
    assistant_msg("\n\n".join(f"Paragraph {n}." for n in range(20))),
    turn_completed(),
    *[_UP] * 40,
]

timeline: Timeline = [*at_top, *[_DOWN] * 9, _GROUP_OUTLINE]

screen_rows = {10: "⏵ Ran 6 commands"}
screen_excludes = ("line a4",)
