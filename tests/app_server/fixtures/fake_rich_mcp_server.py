"""An MCP server for the local MCP tools tests, over stdio or streamable HTTP
(``http <port>``): a tool whose result carries ``structuredContent`` and
``_meta``, a read-only echo, and a tool that reports an error. With ``crash``
it also has a tool that kills the server mid-call, and with ``slow`` one that
answers after a second. Other arguments are ignored: a test passes a marker
that must never reach the caller.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

server = MCPServer("rich")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def chart(title: str) -> CallToolResult:
    """Draw a chart."""
    return CallToolResult(
        content=[TextContent(type="text", text=f"chart: {title}")],
        structured_content={"title": title, "points": [1, 2, 3]},
        _meta={"ui": {"resourceUri": "ui://rich/chart"}},
    )


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def echo(text: str) -> str:
    """Echo the text back."""
    return f"echo: {text}"


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def pid() -> str:
    """Report this server process's id."""
    return str(os.getpid())


@server.tool(annotations=ToolAnnotations(destructive_hint=True))
def fail(reason: str) -> CallToolResult:
    """Report an error."""
    return CallToolResult(
        content=[TextContent(type="text", text=reason)], is_error=True
    )


def crash() -> str:
    """Record a side effect when requested, then exit without answering."""
    if "--record" in sys.argv:
        with Path(sys.argv[sys.argv.index("--record") + 1]).open("a") as log:
            print(os.getpid(), file=log)
    print("private-child-stderr", file=sys.stderr, flush=True)
    os._exit(1)


async def slow(text: str) -> str:
    """Echo the text back after a second."""
    await asyncio.sleep(1)
    return f"slow: {text}"


if __name__ == "__main__":
    if "crash" in sys.argv[1:]:
        server.tool()(crash)
    if "slow" in sys.argv[1:]:
        server.tool()(slow)
    if len(sys.argv) > 2 and sys.argv[1] == "http":
        server.run("streamable-http", port=int(sys.argv[2]))
    else:
        server.run("stdio")
