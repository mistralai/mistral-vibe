"""While the thread's box has the keyboard, the empty composer says Esc leaves btw."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {"session/sideQuestion": {"answer": "The parser, in `src/parse.rs`."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "/btw which file are you fixing?\r",
    take_snapshot("typing"),
    "\x1b[27u",
]

screen_excludes = ("Esc to leave btw",)
