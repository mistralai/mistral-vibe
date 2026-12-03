"""A space typed after a full composer row shows at the start of the next row, the caret after it."""

from __future__ import annotations

from e2e.app_server.config import COLUMNS
from e2e.app_server.scenario import Timeline

timeline: Timeline = ["a" * (COLUMNS - 3), " "]

screen_cursor = (36, 3)
