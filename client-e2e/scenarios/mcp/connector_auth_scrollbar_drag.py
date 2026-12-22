"""In a short terminal, dragging the connector sign-in box's scrollbar scrolls its options."""

from __future__ import annotations

from e2e.app_server.mcp import connector, handshake as mcp_handshake, server, tool
from e2e.app_server.scenario import Timeline, resize

handshake = mcp_handshake([
    server("filesystem", tools=[tool("read_file", "Read a file")]),
    connector("gmail", status="needs_auth"),
])
handshake["connectors/auth/read"] = {
    "url": "https://auth.example.invalid/connectors/gmail"
}

_DOWN = "\x1b[B"
_PRESS = "\x1b[<0;78;8M"
_DRAG = "\x1b[<32;78;11M"
_RELEASE = "\x1b[<0;78;11m"

# The box keeps 3 of its 5 option lines; the drag brings the last one in.
timeline: Timeline = ["/mcp\r", _DOWN, "\r", resize(16, 80), _PRESS, _DRAG, _RELEASE]
screen_contains = ("Manually show the URL",)
screen_excludes = ("This connector requires authentication",)
