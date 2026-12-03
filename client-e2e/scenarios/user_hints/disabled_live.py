"""Turning `enable_user_hints` off mid-session hides a shown working tip without a restart."""

from __future__ import annotations

from e2e.app_server.events import runtime_updated, turn_started, user_msg
from e2e.app_server.scenario import Timeline, advance

_TIP = "Run `/branch` to fork this conversation into a new session without changing this one."
_update = runtime_updated()
_update["params"]["runtime"]["config"]["enableUserHints"] = False

env = {"VIBE_REPLAY_USER_HINT": _TIP}

screen_contains = ("Generating…",)
screen_excludes = ("Tip:",)

timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    _update,
    {"release": 3},
    advance(30000),
    {"release": 1},
]
