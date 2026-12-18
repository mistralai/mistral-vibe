"""On a terminal shrunk to 12 rows, the shown note stays inside its box, above the hints and the bottom border."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, resize, take_snapshot

_LONG = "\n".join(f"line {number}: research about the API" for number in range(1, 61))

handshake = {
    "session/scratchpad/read": {
        "files": [
            {"path": "research/api-notes.md", "content": _LONG, "truncated": False}
        ],
        "omittedFiles": 0,
    }
}
request_methods = {"session/scratchpad/read"}

timeline: Timeline = ["/scratchpad\r", "\r", resize(12, 80), take_snapshot()]

screen_contains = (
    "Scratchpad · research/api-notes.md",
    "line 1: research about the API",
    "Esc back",
)
