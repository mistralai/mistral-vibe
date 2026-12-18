"""Hovering the thread's left rail draws all of it heavy, showing a click folds the thread."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

# SGR button 35 is pointer motion with no button held, in 1-based terminal coordinates.
_HOVER_RAIL = "\x1b[<35;1;12M"

handshake = {"session/sideQuestion": {"answer": "Yes, the tests cover it."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "/btw is the parser tested?\r",
    _HOVER_RAIL,
    take_snapshot("hovered"),
]

screen_contains = ("┃ > is the parser tested?", "┃   Yes, the tests cover it.")
screen_excludes = ("│",)
