"""`/resume` lists a session made with `/branch`, which keeps its source as parent."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.sessions_page._sessions import listed, session

_SOURCE = "00000000-0000-4000-8000-000000000002"

handshake = listed(
    session(1, "Branched copy", parentSessionId=_SOURCE), session(2, "Original work")
)
screen_contains = ("Branched copy", "Original work")

timeline: Timeline = ["/resume", "\r"]
