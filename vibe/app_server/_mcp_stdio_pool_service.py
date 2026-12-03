"""Process-owned MCP stdio subprocess pool shared across channels and sessions."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import MCPStdioPool, McpStdioPoolPolicy


class MCPStdioPoolService:
    def __init__(self, *, policy: McpStdioPoolPolicy | None = None) -> None:
        self._policy = policy
        self._pool: MCPStdioPool | None = None
        self._closed = False
        self._lock = threading.Lock()

    def pool(self) -> MCPStdioPool:
        with self._lock:
            if self._pool is None:
                from mistralai_vibe_local_harness.vibe import MCPStdioPool

                self._pool = MCPStdioPool(policy=self._policy, closed=self._closed)
            return self._pool

    async def close(self) -> None:
        with self._lock:
            self._closed = True
            pool = self._pool
        if pool is not None:
            await pool.aclose()


__all__ = ["MCPStdioPoolService"]
