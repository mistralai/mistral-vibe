"""The caret after a full composer row starts the next row, so it never takes the terminal's last column."""

from __future__ import annotations

from e2e.app_server.config import COLUMNS
from e2e.app_server.scenario import Timeline, take_snapshot

env = {"VIBE_THEME": "textual-dark"}
handshake = {
    "config/read": {"config": {"theme": "textual-dark"}},
    "runtime/read": {"runtime": {"config": {"theme": "textual-dark"}}},
}

# The `> ` marker takes 2 columns and the right margin the last one.
_FULL_ROW = "a" * (COLUMNS - 3)

timeline: Timeline = [_FULL_ROW, take_snapshot()]

screen_cursor = (36, 2)
