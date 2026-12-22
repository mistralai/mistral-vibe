"""Dragging the PR window's scrollbar scrolls the PR list."""

from __future__ import annotations

from e2e.app_server.events import artifact
from e2e.app_server.scenario import Timeline
from scenarios.artifacts._rail import OPEN_PRS

_PRS = [
    artifact(
        f"artifact-pr-{number}",
        number=number,
        url=f"https://github.com/mistral-ai/vibe/pull/{number}",
        discovered_at=f"2026-08-27T{number - 100:02d}:00:00Z",
        display_title=f"Listed change {number - 100:02d}",
    )
    for number in range(101, 124)
]

handshake = {
    "artifacts/list": {"artifacts": _PRS},
    "artifacts/sync": {},
    "artifacts/markViewed": {},
}
request_methods = {"artifacts/list", "artifacts/sync", "artifacts/markViewed"}

_PRESS = "\x1b[<0;118;30M"
_DRAG = "\x1b[<32;118;40M"
_RELEASE = "\x1b[<0;118;40m"

timeline: Timeline = [*OPEN_PRS, _PRESS, _DRAG, _RELEASE]
screen_contains = ("Listed change 01",)
screen_excludes = ("Listed change 23",)
