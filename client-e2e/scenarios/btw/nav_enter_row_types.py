"""Enter on a folded thread's row in navigation mode unfolds it and gives its box the keyboard."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_CTRL_X = "\x18"

handshake = {"session/sideQuestion": {"answer": "Yes, the tests cover it."}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (24, 80)},
    "fix the parser\r",
    "/btw is the parser tested?\r",
    "\x1b[27u",
    _CTRL_X,
    "\r",
    "and the lexer",
]

screen_contains = ("Yes, the tests cover it.", "> and the lexer", "Esc back")
