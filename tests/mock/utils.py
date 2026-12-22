from __future__ import annotations

from collections.abc import AsyncGenerator

from vibe.core.llm.completion import UtilityReply, UtilityTokenUsage
from vibe.core.types import ToolStreamEvent


def utility_reply(text: str = "Hello!") -> UtilityReply:
    return UtilityReply(
        text=text,
        usage=UtilityTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        finish_reason="stop",
    )


async def collect_result[T](gen: AsyncGenerator[ToolStreamEvent | T]) -> T:
    result = None
    async for item in gen:
        if not isinstance(item, ToolStreamEvent):
            result = item
    if result is None:
        raise RuntimeError("Generator did not yield a result")
    return result
