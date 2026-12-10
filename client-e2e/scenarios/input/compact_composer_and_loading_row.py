"""The composer starts at one content row under a one-row loading area and grows as lines are added."""

from __future__ import annotations

from e2e.app_server.config import COLUMNS
from e2e.app_server.scenario import Timeline, take_snapshot

timeline: Timeline = [
    take_snapshot("startup"),
    "first\nsecond",
    take_snapshot("multiline"),
]

screen_rows = {36: "> first", 37: "  second", 38: "─" * COLUMNS}
screen_cursor = (37, 8)
