"""`/export <path>` reads every history page, writes the Markdown file and names it in a notice."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.export._files import HANDSHAKE, fresh

_PATH = fresh("chat.md")

handshake = HANDSHAKE
request_methods = {"session/history/list"}
timeline: Timeline = [f"/export {_PATH}\r"]
screen_contains = (f"Exported to {_PATH}",)
