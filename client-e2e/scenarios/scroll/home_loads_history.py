"""One Home on an empty prompt reaches a resumed session's first message, paging all older history in."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.scroll._history import handshake as _handshake, page

handshake = _handshake({"items": page(0, 20), "nextCursor": None})
client_args = ("-c",)
request_methods = {"session/continue", "session/history/list"}
screen_contains = ("Saved message 00", "Saved message 01")

timeline: Timeline = ["\x1b[H"]
