"""`/config` typed during a turn waits under the queue header, then opens once the turn ends."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"workspace/prompt/prepare": {"prompt": {"promptText": None}}}
screen_contains = ("─ Settings ─",)
screen_excludes = ("» Waiting", "Slash commands cannot be queued")

# The first release is the three events below plus the queue update the harness adds after `turn/started`.
timeline: Timeline = [
    "long task\r",
    turn_started(),
    user_msg("long task"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    "/config\r",
    take_snapshot("waiting"),
    {"release": 1},
    take_snapshot("ran"),
]
