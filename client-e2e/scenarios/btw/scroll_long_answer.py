"""A long side answer scrolls like the chat: the wheel brings its start back."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

ANSWER = "Files touched so far:\n\n" + "\n".join(
    f"- `src/step_{n}.rs`" for n in range(1, 31)
)
_WHEEL_UP = "\x1b[<64;10;5M"

handshake = {"session/sideQuestion": {"answer": ANSWER}}
request_methods = {"session/sideQuestion"}

timeline: Timeline = [
    {"resize": (30, 80)},
    "/btw which files did you touch?\r",
    take_snapshot("bottom"),
    _WHEEL_UP * 10,
]

screen_contains = ("Files touched so far:",)
