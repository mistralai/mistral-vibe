"""A prompt typed in the thread is a follow-up that sends the earlier exchange with it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"session/sideQuestion": {"answer": "The parser, in `src/parse.rs`."}}
request_methods = {"session/sideQuestion", "session/turn/enqueue"}

timeline: Timeline = [
    "/btw which file are you fixing?\r",
    "and why that one?\r",
    {"resize": (24, 80)},
    take_snapshot(),
]

screen_contains = ("> which file are you fixing?", "> and why that one?")
