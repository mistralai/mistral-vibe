"""On a light truecolor theme, the user message band darkens the background."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_THEME": "textual-light"}
handshake = {
    "config/read": {"config": {"theme": "textual-light"}},
    "runtime/read": {"runtime": {"config": {"theme": "textual-light"}}},
}
timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg("Hi. What do you need?"),
    turn_completed(),
    take_snapshot(),
]
