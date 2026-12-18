"""A click on the thread's row opens the thread again where the row was, and typing brings its box into view."""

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
    take_snapshot("reopened"),
    "and the lexer",
]

screen_contains = ("Yes, the tests cover it.", "> and the lexer", "Esc back")
