"""Click the model below a wrapped label without saving its neighbour."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

timeline: Timeline = [
    "/config\r",
    "\r",
    "\x1b[<0;96;11M\x1b[<0;96;11m",
    take_snapshot(),
]
