"""Dragging the loop manager's scrollbar scrolls the list of loops."""

from __future__ import annotations

from e2e.app_server.events import scheduled_loop
from e2e.app_server.scenario import Timeline

_LOOPS = [
    scheduled_loop(
        f"loop-{index:02}",
        f"Watch {index:02}\nCheck number {index:02}.",
        in_seconds=60 * (index + 1),
        interval_seconds=3_600,
    )
    for index in range(40)
]
handshake = {
    "session/start": {"state": {"session": {"harness": "unified", "loops": _LOOPS}}}
}

_PRESS = "\x1b[<0;118;20M"
_DRAG = "\x1b[<32;118;39M"
_RELEASE = "\x1b[<0;118;39m"

timeline: Timeline = ["/loop\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("Watch 39",)
screen_excludes = ("Watch 05",)
