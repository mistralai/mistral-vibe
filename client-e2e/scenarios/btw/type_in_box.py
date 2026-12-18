"""The thread has its own input box under its last answer, and typing goes there."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"session/sideQuestion": {"answer": "The parser, in `src/parse.rs`."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "/btw which file are you fixing?\r",
    "and why that",
    take_snapshot("typing"),
]

screen_contains = ("> which file are you fixing?", "> and why that", "Esc back")
