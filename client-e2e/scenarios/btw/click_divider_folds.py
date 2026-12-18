"""A click on the open thread's divider folds it back into its row in the main chat."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot

_CLICK_ROW = "\x1b[<0;10;11M\x1b[<0;10;11m"

handshake = {"session/sideQuestion": {"answer": "Yes, the tests cover it."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "fix the parser\r",
    "/btw is the parser tested?\r",
    "\x1b[27u",
    _CLICK_ROW,
    take_snapshot("unfolded"),
    advance(600),
    _CLICK_ROW,
]

screen_contains = ("⏵ btw · is the parser tested? · 1 question",)
screen_excludes = ("Yes, the tests cover it.", "Esc back")
