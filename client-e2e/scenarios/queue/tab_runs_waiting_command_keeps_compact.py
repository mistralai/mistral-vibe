"""Tab runs the `/config` waiting behind a queued `/compact`; after Esc closes the settings page, `/compact` is still queued behind the held prompt."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    queued_turn,
    turn_interrupted,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

handshake = {"workspace/prompt/prepare": {"prompt": {"promptText": None}}}
held = [queued_turn(2, "coucou")]
on_request = {
    "turn/interrupt": [turn_interrupted(), turn_queue_updated(held, paused=True)]
}

timeline: Timeline = [
    "long task\r",
    turn_started(),
    user_msg("long task"),
    assistant_msg("Working on it."),
    {"release": 4},
    "coucou\r",
    "/compact\r",
    "/config\r",
    "\t",
    "\x1b",
]

screen_contains = ("» Queued — Enter to send · ↑ to edit", "> coucou", "> /compact")
screen_excludes = ("was dropped",)
