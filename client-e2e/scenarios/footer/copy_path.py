"""The footer's cwd is one button that copies the whole path, even once shortened: no icon follows it, hovering it tints the shortened path, and a click copies the whole path."""

from __future__ import annotations

from e2e.app_server.config import ROWS
from e2e.app_server.scenario import Timeline, resize, take_snapshot

env = {"SSH_TTY": "/dev/pts/0"}

_COLUMNS = 20
_LEFT = "…/workdir"
_RIGHT = "ctx   0%"
screen_rows = {ROWS - 1: _LEFT.ljust(_COLUMNS - len(_RIGHT)) + _RIGHT}

# SGR mouse coordinates are 1-indexed; the second cell of the shortened cwd.
_HOVER = f"\x1b[<35;2;{ROWS}M"
_CLICK = f"\x1b[<0;2;{ROWS}M\x1b[<0;2;{ROWS}m"

expected_clipboard = "/test/workdir"
screen_contains = ("Copied",)

# The full-width frame shows the whole cwd; narrowing shortens it, then hover and click.
timeline: Timeline = [
    resize(ROWS, _COLUMNS),
    take_snapshot(),
    _HOVER,
    take_snapshot(),
    _CLICK,
    take_snapshot(),
]
