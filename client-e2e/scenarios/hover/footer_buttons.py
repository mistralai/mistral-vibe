"""Hovering the footer's `← sessions` button tints it alone, not its separator; hovering the cwd tints the whole path."""

from __future__ import annotations

from e2e.app_server.config import ROWS
from e2e.app_server.scenario import Timeline, take_snapshot
from e2e.pty.mouse import hover

# The footer reads `← sessions · /test/workdir`; columns are 1-based.
_SESSIONS_COL = 4
_PATH_COL = 16

timeline: Timeline = [
    hover(_SESSIONS_COL, ROWS),
    take_snapshot(),
    hover(_PATH_COL, ROWS),
    take_snapshot(),
]

screen_contains = ("sessions", "/test/workdir")
