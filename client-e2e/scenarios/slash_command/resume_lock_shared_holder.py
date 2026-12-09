"""On the shared app server, a session another CLI holds locks its row, which names that CLI and refuses to open."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

_SAVED = "00000000-0000-4000-8000-000000000003"
_CLIENT = {"clientPid": 41234, "executable": "vibe-rs", "terminal": "ttys003"}

# The shared server holds every CLI's lease itself, so the holder pid is this client's own server's.
handshake = {
    "initialize": {"processId": 4242},
    "session/lease/subscribe": {
        "held": [
            {"sessionId": _SAVED, "leaseHolder": {"processId": 4242, "client": _CLIENT}}
        ]
    },
}
request_methods = {"session/lease/subscribe"}

# Enter submits /resume, Up selects the row another CLI holds, and its Enter is refused locally, naming that CLI.
timeline: Timeline = ["/resume", "\r", "\x1b[A", "\r"]

screen_contains = (
    "ttys003 · vibe-rs · pid 41234",
    "This session is open in another Vibe (ttys003 · vibe-rs · pid 41234)",
)
screen_excludes = ("Resuming…", "Resumed session")
