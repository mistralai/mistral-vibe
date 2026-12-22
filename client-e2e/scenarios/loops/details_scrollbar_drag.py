"""Dragging the loop manager details pane's scrollbar scrolls the highlighted loop's instructions."""

from __future__ import annotations

from e2e.app_server.events import scheduled_loop
from e2e.app_server.scenario import Timeline

_INSTRUCTIONS = "\n".join(f"Instruction step {index:02d}." for index in range(1, 61))
_LOOPS = [
    scheduled_loop(
        "soon", f"PR watch #42\n{_INSTRUCTIONS}", in_seconds=290, interval_seconds=1_200
    ),
    scheduled_loop(
        "later",
        "Nightly report\nSummarize the day.",
        in_seconds=3_600,
        interval_seconds=86_400,
    ),
]
handshake = {
    "session/start": {"state": {"session": {"harness": "unified", "loops": _LOOPS}}}
}

_PRESS = "\x1b[<0;118;21M"
_DRAG = "\x1b[<32;118;40M"
_RELEASE = "\x1b[<0;118;40m"

timeline: Timeline = ["/loop\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("Instruction step 60.",)
screen_excludes = ("Instruction step 05.",)
