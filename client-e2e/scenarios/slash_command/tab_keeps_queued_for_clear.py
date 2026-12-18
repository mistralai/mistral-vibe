"""Tab on a `/clear` waiting behind a queued prompt neither interrupts the turn nor clears the prompt."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_started, user_msg
from e2e.app_server.scenario import Timeline

handshake = {"workspace/prompt/prepare": {"prompt": {"promptText": None}}}
screen_contains = ("Working on it.", "next step", "/clear runs after these")
screen_excludes = ("Interrupted", "Tab to run it now", "New conversation started")

timeline: Timeline = [
    "long task\r",
    turn_started(),
    user_msg("long task"),
    assistant_msg("Working on it."),
    {"release": 4},
    "next step\r",
    "/clear\r",
    "\t",
]
