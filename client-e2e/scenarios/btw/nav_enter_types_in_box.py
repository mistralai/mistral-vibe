"""Navigation mode lands on the thread's input box, and Enter there gives it the keyboard for a follow-up."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_CTRL_X = "\x18"

handshake = {"session/sideQuestion": {"answer": "The parser, in `src/parse.rs`."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "/btw which file are you fixing?\r",
    _CTRL_X,
    "\r",
    "and why that one?\r",
    take_snapshot("follow_up"),
]

screen_contains = ("> and why that one?",)
