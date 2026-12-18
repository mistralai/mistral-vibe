"""Copying a working tip keeps the tip under the reply, the rail chip and the notice on the blank row above the loading row."""

from __future__ import annotations

from e2e.app_server.events import todo, todo_item, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_DRAG_BRANCH = "\x1b[<0;12;13M\x1b[<32;18;13M\x1b[<0;18;13m"

env = {"VIBE_REPLAY_USER_HINT": _TIP, "SSH_TTY": "/dev/pts/0"}

expected_clipboard = "/branch"
screen_contains = ("Copied", "≡ 0/1", "? Tip: Run /branch")

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    todo([todo_item("t1", "Ship hints", "in_progress")]),
    {"release": 4},
    advance(30000),
    _DRAG_BRANCH,
]
