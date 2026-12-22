"""Dragging the background tasks window's scrollbar thumb scrolls its list."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.rail._fixtures import CTRL_X, SETUP

handshake = {
    "session/start": {
        "state": {
            "backgroundProcesses": [
                {
                    "processId": f"process-{index}",
                    "command": f"task-{index:02}",
                    "status": "running",
                    "createdAt": "2026-08-24T17:41:00Z",
                }
                for index in range(30)
            ]
        }
    }
}

# The thumb covers rows 28-32 of column 118; the drag ends on the bottom border (1-based SGR coordinates).
_DRAG = "\x1b[<0;118;29M\x1b[<32;118;39M\x1b[<0;118;39m"

timeline: Timeline = [*SETUP, CTRL_X, "b", _DRAG]

screen_contains = ("task-29",)
screen_excludes = ("task-00",)
