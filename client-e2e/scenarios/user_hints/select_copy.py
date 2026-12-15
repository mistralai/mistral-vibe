"""Copying across a wrapped tip rejoins its lines and keeps it visible during the copy notice."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, resize

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_DRAG_TIP = "\x1b[<0;8;11M\x1b[<32;34;12M\x1b[<0;34;12m"

env = {"VIBE_REPLAY_USER_HINT": _TIP, "SSH_TTY": "/dev/pts/0"}

expected_clipboard = _TIP.replace("`", "")
screen_contains = ("? Tip: Run /branch", "session without changing this one.", "Copied")

timeline: Timeline = [
    resize(30, 60),
    "hi\r",
    turn_started(),
    user_msg("hi"),
    {"release": 3},
    advance(30000),
    _DRAG_TIP,
]
