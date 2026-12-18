"""A thread reopened from its row opens where the row was, with later messages below it."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_CLICK_ROW = "\x1b[<0;10;11M\x1b[<0;10;11m"

handshake = {"session/sideQuestion": {"answer": "The parser, in src/parse.rs."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (30, 80)},
    "fix the parser\r",
    "/btw which file?\r",
    "\x1b[27u",
    "then add tests\r",
    _CLICK_ROW,
    take_snapshot("opened"),
]

screen_contains = (
    "⏷ btw · answered from the conversation above",
    "> which file?",
    "Esc back",
)
