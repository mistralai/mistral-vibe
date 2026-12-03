"""Up from the line under a full composer row stops on the cursor's row after it."""

from __future__ import annotations

from e2e.app_server.config import COLUMNS
from e2e.app_server.scenario import Timeline

timeline: Timeline = ["a" * (COLUMNS - 3), "\n", "ef", "\x1b[A"]

screen_rows = {35: "> " + "a" * (COLUMNS - 3), 37: "  ef"}
screen_cursor = (36, 2)
