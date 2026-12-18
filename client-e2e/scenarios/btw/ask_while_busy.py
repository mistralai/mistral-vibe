"""`/btw` shows the conversation, then the side thread, while the turn keeps running."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

ANSWER = "It is **renaming** `parse_args` to `parse_cli` across the crate."

handshake = {"session/sideQuestion": {"answer": ANSWER}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    "rename parse_args\r",
    turn_started(),
    user_msg("rename parse_args"),
    "/btw what are you doing right now?\r",
    {"resize": (24, 80)},
    take_snapshot(),
]

screen_contains = (
    "> rename parse_args",
    "btw · answered from the conversation above",
    "> what are you doing right now?",
    "It is renaming parse_args to parse_cli across the crate.",
    "Esc back",
)
