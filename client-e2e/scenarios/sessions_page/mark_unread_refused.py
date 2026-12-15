"""`u` refuses the current session, one open in another Vibe and one an older Vibe saved, without a request; a server failure says so."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.sessions_page._sessions import listed, session

_HELD = "00000000-0000-4000-8000-000000000002"

handshake = {
    **listed(
        session(1, "Current work"),
        session(2, "Docs refresh"),
        session(3, "Old notes", harness="legacy"),
        session(4, "Release notes"),
    ),
    "session/lease/subscribe": {
        "held": [{"sessionId": _HELD, "leaseHolder": {"processId": 4242}}]
    },
    "session/markAsUnseen": {
        "error": {"code": "internal_error", "message": "disk full"}
    },
}
request_methods = {"session/markAsUnseen", "session/markAsSeen"}

_DOWN = "\x1b[B"

timeline: Timeline = [
    "/sessions",
    "\r",
    "u",
    take_snapshot("current"),
    _DOWN,
    "u",
    take_snapshot("open_elsewhere"),
    _DOWN,
    "u",
    take_snapshot("legacy"),
    _DOWN,
    "u",
    take_snapshot("failed"),
]
