"""Dragging left after a double press in the composer keeps the anchor word and snaps to whole words."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}
expected_clipboard = "hello world"

_PRESS = "\x1b[<0;12;38M\x1b[<0;12;38m"
_DRAG = "\x1b[<0;12;38M\x1b[<32;6;38M\x1b[<0;6;38m"

timeline: Timeline = ["hello world foo", f"{_PRESS}{_DRAG}"]
