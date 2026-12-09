"""An MCP server's tool result as the app server returns it to a client."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vibe.app_server.protocol import McpAppToolResult

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe._mcp_models import MCPNormalizedResult


class StructuredContentNotObjectError(ValueError):
    """The server's ``structuredContent`` is not a JSON object, as MCP requires."""


def mcp_app_tool_result(result: MCPNormalizedResult) -> McpAppToolResult:
    """The server's ``CallToolResult``, unchanged: ``content``,
    ``structuredContent``, ``_meta`` and ``isError``.
    """
    if result.structured_content is not None and not isinstance(
        result.structured_content, dict
    ):
        raise StructuredContentNotObjectError(
            "The MCP server returned structuredContent that is not an object"
        )
    return McpAppToolResult.model_validate({
        "content": list(result.content),
        "structuredContent": result.structured_content,
        "_meta": result.meta,
        "isError": result.is_error,
    })


__all__ = ["StructuredContentNotObjectError", "mcp_app_tool_result"]
