"""A click on the composer gives it the keyboard back and folds the thread: what is typed there goes to the agent."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_CLICK_COMPOSER = "\x1b[<0;10;22M\x1b[<0;10;22m"

handshake = {"session/sideQuestion": {"answer": "Yes, the tests cover it."}}
request_methods = {"session/sideQuestion", "session/turn/enqueue"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "/btw is the parser tested?\r",
    _CLICK_COMPOSER,
    "run the tests\r",
    take_snapshot("prompted"),
]

screen_contains = ("⏵ btw · is the parser tested? · 1 question", "> run the tests")
screen_excludes = ("Yes, the tests cover it.",)
