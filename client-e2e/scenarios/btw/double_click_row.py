"""A double click on the thread's row opens and folds it again, selecting no word."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_CLICK = "\x1b[<0;10;11M\x1b[<0;10;11m"

handshake = {"session/sideQuestion": {"answer": "Yes, the tests cover it."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "fix the parser\r",
    "/btw is the parser tested?\r",
    "\x1b[27u",
    _CLICK,
    _CLICK,
    take_snapshot("folded"),
]

screen_contains = ("⏵ btw · is the parser tested? · 1 question",)
screen_excludes = ("Yes, the tests cover it.", "Esc back")
