"""Dragging after a triple press in the composer snaps the range to whole lines."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}

expected_clipboard = "a draft in the composer"

_PRESS = "\x1b[<0;10;38M\x1b[<0;10;38m"
_DRAG = "\x1b[<0;10;38M\x1b[<32;19;38M\x1b[<0;19;38m"

timeline: Timeline = [
    "a draft in the composer",
    f"{_PRESS}{_PRESS}{_DRAG}",
    take_snapshot(),
]
