"""Each /btw starts another thread with its own row; a row hovers like a button and a click re-enters its thread."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_HOVER_SECOND = "\x1b[<35;10;13M"
_CLICK_FIRST = "\x1b[<0;10;11M\x1b[<0;10;11m"

handshake = {"session/sideQuestion": {"answer": "An answer."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "fix the parser\r",
    "/btw which file?\r",
    "\x1b[27u",
    "/btw is it tested?\r",
    "\x1b[27u",
    _HOVER_SECOND,
    take_snapshot("hover"),
    _CLICK_FIRST,
]

screen_contains = ("> which file?", "An answer.")
screen_excludes = ("> is it tested?",)
