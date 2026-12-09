"""A failed summarize from here settles its status row on the error and keeps every turn."""

from __future__ import annotations

from scenarios.rewind._summarize import handshake as _handshake, timeline

__all__ = ["timeline"]

handshake = {
    **_handshake,
    "session/rewind/summarize": {
        "error": {
            "code": "internal_error",
            "message": "Could not summarize the conversation: provider unavailable",
        }
    },
}
request_methods = {"session/rewind/summarize"}

screen_contains = (
    "Error: Could not summarize the conversation: provider unavailable",
    "Going on with the parser.",
)
