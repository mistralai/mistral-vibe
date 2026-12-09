"""Dragging across a rendered tip copies its text and keeps the tip visible during the copy notice."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_DRAG_BRANCH = "\x1b[<0;12;11M\x1b[<32;18;11M\x1b[<0;18;11m"

env = {"VIBE_REPLAY_USER_HINT": _TIP, "SSH_TTY": "/dev/pts/0"}

expected_clipboard = "/branch"
screen_contains = ("? Tip: Run /branch", "Copied")

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    {"release": 3},
    advance(30000),
    _DRAG_BRANCH,
]
