"""Clicking a blank composer row maps to the nearest document line safely."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

# A click past the end of an empty second visual row must resolve cleanly
# without manufacturing an out-of-bounds byte position past UTF-8 text.
_BLANK_ROW_CLICK = "\x1b[<0;8;38M\x1b[<0;8;38m"

timeline: Timeline = ["café naïve\n", _BLANK_ROW_CLICK, take_snapshot()]
