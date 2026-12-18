"""An MCP server whose ``text`` tool answers with exactly ``size`` characters, over stdio or
streamable HTTP (``http <port>``). The answer is ``<``, a repeating ``abcdefghij`` and ``>``,
so a cut or a change shows at either end and in the hash.
"""

from __future__ import annotations

import sys

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

server = MCPServer("sized")


def sized_text(size: int) -> str:
    if size < 2:
        return "<>"[:size]
    return "<" + ("abcdefghij" * (size // 10 + 1))[: size - 2] + ">"


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def text(size: int) -> str:
    """Return exactly size characters."""
    return sized_text(size)


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def plain(size: int) -> CallToolResult:
    """Return exactly size characters as one text block, with no structured content."""
    return CallToolResult(content=[TextContent(type="text", text=sized_text(size))])


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "http":
        server.run("streamable-http", port=int(sys.argv[2]))
    else:
        server.run("stdio")
