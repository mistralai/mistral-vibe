from __future__ import annotations

import asyncio
from collections.abc import Awaitable
import time


async def watching_the_loop[T](action: Awaitable[T]) -> tuple[T, float]:
    """``action``'s result, and the longest the loop went without running."""
    longest = 0.0
    done = asyncio.Event()

    async def tick() -> None:
        nonlocal longest
        last = time.monotonic()
        while not done.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            longest = max(longest, now - last)
            last = now

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0)
    try:
        result = await action
    finally:
        done.set()
        await ticker
    return result, longest
