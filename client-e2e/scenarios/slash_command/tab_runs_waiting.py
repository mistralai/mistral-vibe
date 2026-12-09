"""Tab interrupts the turn the slash command waits for and runs the command at once."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"workspace/prompt/prepare": {"prompt": {"promptText": None}}}
screen_contains = ("─ Settings ─",)
screen_excludes = ("» Waiting",)

timeline: Timeline = [
    "long task\r",
    turn_started(),
    user_msg("long task"),
    assistant_msg("Working on it."),
    {"release": 4},
    "/config\r",
    "\t",
    take_snapshot(),
]
