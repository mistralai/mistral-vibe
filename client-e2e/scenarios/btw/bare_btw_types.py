"""A bare `/btw` opens an empty thread, and what is typed there is the side question."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"session/sideQuestion": {"answer": "Nothing has changed yet."}}
request_methods = {"session/sideQuestion", "session/turn/enqueue"}

timeline: Timeline = ["/btw\r", "what changed?\r"]

screen_contains = ("> what changed?", "Nothing has changed yet.", "Esc back")
