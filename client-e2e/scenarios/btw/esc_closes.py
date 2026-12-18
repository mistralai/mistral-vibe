"""Esc goes back to the main chat without interrupting the turn, leaving a row that reopens the thread."""

from __future__ import annotations

from e2e.app_server.events import turn_started, user_msg
from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"session/sideQuestion": {"answer": "Yes, the tests cover it."}}
request_methods = {"session/sideQuestion", "turn/interrupt"}

timeline: Timeline = [
    "fix the parser\r",
    turn_started(),
    user_msg("fix the parser"),
    "/btw is the parser tested?\r",
    "\x1b[27u",
    {"resize": (24, 80)},
    take_snapshot(),
]

screen_contains = ("> fix the parser", "⏵ btw · is the parser tested? · 1 question")
screen_excludes = ("Yes, the tests cover it.", "Esc back")
