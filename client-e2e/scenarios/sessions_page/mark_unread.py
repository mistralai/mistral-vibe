"""`u` marks the highlighted session unread, then read again: its marker turns from ○ to ● and back."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.sessions_page._sessions import listed, session

handshake = {
    **listed(session(1, "Current work"), session(2, "Docs refresh")),
    "session/markAsUnseen": {},
    "session/markAsSeen": {},
}
request_methods = {"session/markAsUnseen", "session/markAsSeen"}

timeline: Timeline = [
    "/sessions",
    "\r",
    "\x1b[B",
    "u",
    take_snapshot("unread"),
    "u",
    take_snapshot("read"),
]
