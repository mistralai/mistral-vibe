"""Reading a stdio MCP server's standard output without copying a message per chunk.

The MCP SDK reads the server's output in 64 KiB chunks and glues each onto the
unfinished message before it looks for the newline, so a message of ``N``
bytes costs about ``N**2 / 64 KiB`` bytes of copying, and the allocator keeps
much of what it freed: a 50 MiB answer leaves the process holding gigabytes.

``MessageJoiningTextReceiveStream`` replaces the SDK's text reader. It decodes
each chunk as the SDK does, keeps the pieces of the unfinished message in a
list, and hands the SDK the complete lines once, joined once. The SDK then
sees the same lines, in the same order, and the same errors as it would from
its own reader.

This is a stopgap for an SDK loop that a later MCP release joins once itself:
when ``test_the_reference_loop_is_still_the_installed_sdks`` fails after an MCP
upgrade, remove this module and its install.
"""

from __future__ import annotations

import logging
from typing import Any

from anyio.streams.text import TextReceiveStream
import mcp.client.stdio as mcp_stdio

logger = logging.getLogger(__name__)


class MessageJoiningTextReceiveStream(TextReceiveStream):
    """Yields the complete lines of the output, a message's chunks joined once."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._unfinished: list[str] = []

    async def receive(self) -> str:
        while True:
            decoded = await super().receive()
            end = decoded.rfind("\n") + 1
            if not end:
                self._unfinished.append(decoded)
                continue
            self._unfinished.append(decoded[:end])
            lines = "".join(self._unfinished)
            self._unfinished = [decoded[end:]] if end < len(decoded) else []
            return lines


def install_message_joining_reader() -> None:
    """Make the SDK's stdio client read through ``MessageJoiningTextReceiveStream``.

    This only saves memory, so an SDK that no longer reads text through the
    replaced name keeps its own reader (correct, but slow on a long message) and
    costs a warning; the tests that run on an MCP upgrade fail instead.
    """
    if getattr(mcp_stdio, "TextReceiveStream", None) is None:
        logger.warning(
            "The MCP SDK's stdio client no longer reads text through "
            "`TextReceiveStream`: large MCP messages are read by the SDK's own reader"
        )
        return
    setattr(mcp_stdio, "TextReceiveStream", MessageJoiningTextReceiveStream)  # noqa: B010 - the SDK does not export the name
