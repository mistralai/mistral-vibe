"""On ANSI dark, the user message band takes the terminal's black."""

from __future__ import annotations

from e2e.app_server.events import assistant_msg, turn_completed, turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_THEME": "ansi-dark"}
handshake = {
    "config/read": {"config": {"theme": "ansi-dark"}},
    "runtime/read": {"runtime": {"config": {"theme": "ansi-dark"}}},
}
timeline: Timeline = [
    "hi\r",
    turn_started(),
    user_msg("hi"),
    assistant_msg("Hi."),
    turn_completed(),
    take_snapshot(),
]
