"""A failed older page ends Home's paging on the oldest loaded message, with a warning."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.scroll._history import handshake as _handshake

handshake = _handshake({"error": {"code": -32603, "message": "history unavailable"}})
client_args = ("-c",)
request_methods = {"session/continue", "session/history/list"}
screen_contains = ("Saved message 20", "Failed to load older messages.")
screen_excludes = ("Saved message 19",)

timeline: Timeline = ["\x1b[H"]
