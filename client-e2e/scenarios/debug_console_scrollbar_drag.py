"""Dragging the /debug console's scrollbar thumb scrolls its log."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

# Log timestamps render in local time; pin UTC so the screen is timezone-free.
env = {"TZ": "UTC"}

handshake = {
    "diagnostics/logs/read": {
        "logs": {
            "entries": [
                {
                    "id": f"entry-{index:02d}",
                    "timestamp": f"2026-01-02T03:{index:02d}:00.000000+00:00",
                    "ppid": 1,
                    "pid": 4242,
                    "level": "INFO",
                    "message": f"log entry {index:02d}",
                    "rawLine": f"2026-01-02T03:{index:02d}:00.000000+00:00 [INFO] log entry {index:02d}",
                }
                for index in range(59, -1, -1)
            ],
            "hasMore": False,
            "cursor": None,
        }
    }
}

# The console opens at its newest entry, thumb on rows 16-40 of column 119; the drag ends on the top row.
_DRAG = "\x1b[<0;119;30M\x1b[<32;119;1M\x1b[<0;119;1m"

timeline: Timeline = ["/debug", "\r", _DRAG]

screen_contains = ("log entry 00",)
screen_excludes = ("log entry 59",)
