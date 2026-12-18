"""Enter shows the highlighted note in place, j and PgDn scroll it, Esc returns to the list on the same note."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

_LONG = "\n".join(f"line {number}: research about the API" for number in range(1, 61))

handshake = {
    "session/scratchpad/read": {
        "files": [
            {"path": "plan.md", "content": "# Plan\n", "truncated": False},
            {"path": "research/api-notes.md", "content": _LONG, "truncated": False},
        ],
        "omittedFiles": 0,
    }
}
request_methods = {"session/scratchpad/read"}

timeline: Timeline = [
    "/scratchpad\r",
    "j",
    "\r",
    "j",
    "\x1b[6~",
    take_snapshot("note"),
    "\x1b",
    take_snapshot("back"),
]

screen_contains = ("plan.md", "research/api-notes.md", "60 lines", "Enter view")
screen_excludes = ("line 30: research about the API",)
