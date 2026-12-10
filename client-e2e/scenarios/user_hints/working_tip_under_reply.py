"""A working tip sits one blank row under a short streamed reply, marked with `?`, and hides once the reply fills the transcript."""

from __future__ import annotations

from e2e.app_server.events import assistant_delta, assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance, take_snapshot

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_REPLY_ID = "streaming-reply"
_LINE = "Streamed reply line {:02d}."

env = {"VIBE_REPLAY_USER_HINT": _TIP, "VIBE_THEME": "mistral-dark"}
handshake = {
    "config/read": {"config": {"theme": "mistral-dark"}},
    "runtime/read": {"runtime": {"config": {"theme": "mistral-dark"}}},
}

screen_contains = ("Streamed reply line 20.",)

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg(_LINE.format(1), entry_id=_REPLY_ID, generation_status="in_progress"),
    *(assistant_delta(_REPLY_ID, "\n\n" + _LINE.format(n)) for n in range(2, 21)),
    {"release": 4},
    advance(30000),
    take_snapshot("short_reply"),
    {"release": 19},
    take_snapshot("full_transcript"),
]
