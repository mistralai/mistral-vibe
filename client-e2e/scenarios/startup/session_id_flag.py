"""`vibe --session-id UUID` starts the interactive session under that ID."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

client_args = ("--session-id", "0B6C3F9E-2D4A-4E8B-9C1F-5A7D3E2B1C0A")
request_methods = {"session/start"}
timeline: Timeline = []
