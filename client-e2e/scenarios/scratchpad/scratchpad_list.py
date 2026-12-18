"""`/scratchpad` opens a bottom app listing each note with its line count, partial notes and omitted ones."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {
    "session/scratchpad/read": {
        "files": [
            {
                "path": "plan.md",
                "content": "# Plan\n- ship the view\n",
                "truncated": False,
            },
            {
                "path": "research/api.txt",
                "content": "Example:\n```\ncurl /v2/items\n```",
                "truncated": False,
            },
            {"path": "dump.json", "content": '{"items": [1, 2', "truncated": True},
        ],
        "omittedFiles": 2,
    }
}
request_methods = {"session/scratchpad/read"}

timeline: Timeline = ["/scratchpad\r", take_snapshot()]

screen_contains = (
    "Scratchpad",
    "plan.md",
    "2 lines",
    "research/api.txt",
    "4 lines",
    "dump.json",
    "1 line, partial",
    "2 more notes not shown: the view reached its size limit.",
    "Enter view",
    "o open in editor",
    "r refresh",
)
