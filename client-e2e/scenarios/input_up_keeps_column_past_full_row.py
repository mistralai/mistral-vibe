"""Up twice from the line under a full composer row lands on that row at the column it started from."""

from __future__ import annotations

from e2e.app_server.config import COLUMNS
from e2e.app_server.scenario import Timeline

timeline: Timeline = ["a" * (COLUMNS - 3), "\n", "ef", "\x1b[A", "\x1b[A"]

screen_cursor = (35, 4)
