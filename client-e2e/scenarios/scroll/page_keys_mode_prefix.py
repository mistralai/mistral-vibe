"""Home keeps the conversation at the bottom while a bare `/` prompt is not empty."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_HOME = "\x1b[H"

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg("\n\n".join(f"a{index:02d}" for index in range(1, 41))),
    turn_completed(),
    "/",
    _HOME,
]

screen_contains = ("a40",)
screen_excludes = ("Jump to bottom",)
