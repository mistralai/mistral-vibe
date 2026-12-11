"""A working tip stays hidden while the reply fills the transcript, so it never takes a transcript row."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_REPLY = "\n\n".join(f"Streamed reply line {n:02d}." for n in range(1, 31))

env = {"VIBE_REPLAY_USER_HINT": _TIP}

screen_contains = ("Streamed reply line 30.",)
screen_excludes = ("Tip:",)

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg(_REPLY, generation_status="in_progress"),
    {"release": 4},
    advance(30000),
    take_snapshot("at_bottom"),
]
