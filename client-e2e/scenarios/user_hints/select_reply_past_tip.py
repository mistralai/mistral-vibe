"""Dragging from the reply down onto a working tip highlights and copies only the reply, never the tip."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_DRAG_PAST_TIP = "\x1b[<0;3;11M\x1b[<32;40;13M\x1b[<0;40;13m"

env = {"VIBE_REPLAY_USER_HINT": _TIP, "SSH_TTY": "/dev/pts/0"}

expected_clipboard = "Streamed reply line 01."
screen_contains = ("? Tip: Run /branch", "Copied")

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg("Streamed reply line 01.", generation_status="in_progress"),
    {"release": 4},
    advance(30000),
    _DRAG_PAST_TIP,
    take_snapshot("drag_past_tip"),
]
