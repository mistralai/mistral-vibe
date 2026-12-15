"""A drag on the footer's copy-path button selects part of the path instead of copying all of it; hovering the selection paints no button hover."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}

# The bottom bar is the last terminal row (40); under replay it reads
# "← sessions · /test/workdir", so "workdir" sits at columns 20-26.
_ROW = 40
# A drag stops before the cell under the pointer, so it ends one cell past the text it selects.
_SELECT = f"\x1b[<0;20;{_ROW}M\x1b[<32;27;{_ROW}M\x1b[<0;27;{_ROW}m"
_HOVER = f"\x1b[<35;22;{_ROW}M"

expected_clipboard = "workdir"

timeline: Timeline = [_SELECT, _HOVER, take_snapshot()]
