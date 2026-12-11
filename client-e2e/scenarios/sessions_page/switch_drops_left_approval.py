"""An approval the left session queued neither opens on the opened session nor holds its loader."""

from __future__ import annotations

from e2e.app_server.events import tool_approval
from e2e.app_server.scenario import Timeline
from scenarios.sessions_page._left_callback import HANDSHAKE, switch_after

handshake = HANDSHAKE
timeline: Timeline = switch_after(
    tool_approval("bash", "shell", {"command": "echo hello"})
)

screen_contains = ("Generating…",)
screen_excludes = ("Waiting for approval", "echo hello")
