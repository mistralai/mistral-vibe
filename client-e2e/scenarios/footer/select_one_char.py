"""A drag from one cell of the footer path to the next selects that one character instead of copying the whole path."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

env = {"SSH_TTY": "/dev/pts/0"}

# "← sessions · /test/workdir" on row 40: "/test/workdir" at columns 14-26.
_ROW = 40
_DRAG = f"\x1b[<0;15;{_ROW}M\x1b[<32;16;{_ROW}M\x1b[<0;16;{_ROW}m"

expected_clipboard = "t"
screen_contains = ("Copied",)

timeline: Timeline = [_DRAG]
