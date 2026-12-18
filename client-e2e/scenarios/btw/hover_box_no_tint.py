"""Hovering the thread's input box leaves it untinted: it is a field to type in."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

# SGR button 35 is pointer motion with no button held, in 1-based terminal coordinates.
_HOVER_BOX = "\x1b[<35;10;16M"

handshake = {"session/sideQuestion": {"answer": "The parser, in `src/parse.rs`."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "/btw which file are you fixing?\r",
    _HOVER_BOX,
    take_snapshot("hovered"),
]

screen_contains = ("> Ask a follow-up",)
