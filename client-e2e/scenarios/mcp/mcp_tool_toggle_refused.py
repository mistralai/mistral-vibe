"""A refused tool enable shows the server's reason, without the error code, and keeps the tool off."""

from __future__ import annotations

from e2e.app_server.mcp import handshake as mcp_handshake, server, tool
from e2e.app_server.scenario import Timeline, take_snapshot

_REASON = "'echo' stays off: your disabled_tools setting matches docs_echo."

handshake = mcp_handshake([server("docs", tools=[tool("echo", "Echo", enabled=False)])])
handshake["mcp/toggle"] = {"error": {"code": "invalid_params", "message": _REASON}}
screen_contains = (_REASON,)
screen_excludes = ("invalid_params", "toggle failed")
timeline: Timeline = ["/mcp docs\r", "e", take_snapshot()]
