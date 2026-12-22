"""Dragging the `/release-notes` pager's scrollbar thumb scrolls the notes."""

from __future__ import annotations

import os

from e2e.app_server.config import WHATS_NEW_HISTORY_FIXTURE
from e2e.app_server.scenario import Timeline

env = {"VIBE_WHATS_NEW_DIR": os.fspath(WHATS_NEW_HISTORY_FIXTURE)}

# The thumb covers rows 6-32 of column 108; the drag ends on the bottom border (1-based SGR coordinates).
_DRAG = "\x1b[<0;108;10M\x1b[<32;108;39M\x1b[<0;108;39m"

timeline: Timeline = ["/release-notes\r", _DRAG]

screen_contains = ("Release notes",)
screen_excludes = ("v9.9.9", "Pager: browse every release")
