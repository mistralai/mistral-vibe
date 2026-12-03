"""Spaces that end a full composer row stay on it; one more space moves the caret a single cell."""

from __future__ import annotations

from e2e.app_server.config import COLUMNS
from e2e.app_server.scenario import Timeline

timeline: Timeline = ["a" * (COLUMNS - 5) + "  ", " "]

screen_cursor = (36, 3)
