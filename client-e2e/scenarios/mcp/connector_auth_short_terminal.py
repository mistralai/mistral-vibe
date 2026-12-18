"""A connector sign-in box with its URL shown clips to a short terminal instead of crashing it."""

from __future__ import annotations

from e2e.app_server.mcp import connector, handshake as mcp_handshake, server, tool
from e2e.app_server.scenario import Timeline, resize, take_snapshot

handshake = mcp_handshake([
    server("filesystem", tools=[tool("read_file", "Read a file")]),
    connector("gmail", status="needs_auth"),
])
handshake["connectors/auth/read"] = {
    "url": "https://auth.example.invalid/connectors/gmail?state=" + "e2e" * 60
}

_DOWN = "\x1b[B"

# Open the connector's auth app, reveal its long URL, then shrink the terminal.
timeline: Timeline = [
    "/mcp\r",
    _DOWN,
    "\r",
    _DOWN + _DOWN,
    "\r",
    resize(12, 80),
    take_snapshot(),
    # Tall enough for the URL and help once the option list shrinks.
    resize(17, 80),
    take_snapshot(),
]

screen_contains = (
    "Connector: gmail",
    "Once authenticated, press r to refresh",
    "Esc back",
)
