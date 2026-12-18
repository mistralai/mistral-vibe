"""A `/config` waiting behind a queued `/compact` shares its `» Queued` header, one Tab for it, one Enter for the compaction."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    model_wait_started,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

env = {"VIBE_REPLAY_SETTLE_BUSY": "1"}
handshake = {"session/start": {"state": {"session": {"harness": "unified"}}}}

timeline: Timeline = [
    "start the build\r",
    turn_started(),
    user_msg("start the build"),
    assistant_msg("The build runs in the background."),
    model_wait_started(),
    {"release": 5},
    "/compact\r",
    "/config\r",
]

screen_contains = (
    "» Queued — /config runs after these · Esc to cancel it · Tab to run it now"
    " · Enter to compact now",
)
screen_excludes = ("Waiting —",)
