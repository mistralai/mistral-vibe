"""Tool-call records a session's projection queues while it builds a read.

A projection learns what to record (a tool call's plugin, its MCP App) while
it builds history for a client, which must not wait on the file. It queues
each record here; they are written in order on the running loop, and ``flush``
waits for what is left, as the session closes or forks.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from vibe.observability.logging import logger

type WriteRecord[V] = Callable[[str, str, V], Awaitable[None]]
"""Persist ``(session_id, tool_call_id, value)``."""


class ToolCallRecordWrites[V]:
    """Write each queued record with ``write``, one at a time, in queue order.

    A single task drains the queue, ``flush`` included, so a record queued
    while another is written never overtakes it. A failed write is logged and
    skipped: what it records still shows while the session is open, and only a
    later reopen would miss it.
    """

    def __init__(self, write: WriteRecord[V], *, what: str) -> None:
        self._write = write
        self._what = what
        self._pending: list[tuple[str, str, V]] = []
        self._writing: asyncio.Task[None] | None = None

    def queue(self, session_id: str, tool_call_id: str, value: V) -> None:
        self._pending.append((session_id, tool_call_id, value))
        try:
            self._drain()
        except RuntimeError:
            # No loop to write from: ``flush`` writes it.
            pass

    def _drain(self) -> asyncio.Task[None]:
        if self._writing is None or self._writing.done():
            self._writing = asyncio.get_running_loop().create_task(
                self._write_pending(), name=f"vibe-record-{self._what}"
            )
        return self._writing

    async def _write_pending(self) -> None:
        while self._pending:
            session_id, tool_call_id, value = self._pending.pop(0)
            try:
                await self._write(session_id, tool_call_id, value)
            except Exception:
                logger.warning(
                    "Could not record the %s of tool call %s",
                    self._what,
                    tool_call_id,
                    exc_info=True,
                )

    async def flush(self) -> None:
        """Write every record still queued, including those queued meanwhile."""
        while self._pending or (self._writing is not None and not self._writing.done()):
            await self._drain()


__all__ = ["ToolCallRecordWrites", "WriteRecord"]
