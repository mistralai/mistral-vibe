from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
import contextvars
import math
import time
from typing import cast

from cachetools import TTLCache

from vibe.core.utils.remote_cache import copy_error

_MISSING = object()


class KeyedCache[K: Hashable, V]:
    """One fetch in flight per key, its value kept ``ttl`` seconds once done; failures are not kept."""

    def __init__(
        self,
        ttl: float = math.inf,
        *,
        maxsize: int = 256,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._values: TTLCache[K, V] = TTLCache(maxsize, ttl, timer=clock)
        self._fetches: dict[K, asyncio.Task[V]] = {}

    def __len__(self) -> int:
        return len(self._values)

    async def get(self, key: K, fetch: Callable[[], Awaitable[V]]) -> V:
        # One read: `in` then `[]` could see the entry expire in between.
        value = self._values.get(key, _MISSING)
        if value is not _MISSING:
            return cast("V", value)
        task = self._fetches.get(key)
        if task is None:
            # In a context of its own, as RemoteCache's: it outlives the session that started it.
            task = self._fetches[key] = asyncio.create_task(
                _awaited(fetch), context=contextvars.Context()
            )
            task.add_done_callback(lambda done: self._settle(key, done))
        try:
            # A caller cancelled leaves the fetch to the others waiting on it.
            return await asyncio.shield(task)
        except Exception as exc:
            # Every waiter gets the same error: each raises its own copy.
            exc.__traceback__ = None
            failed = copy_error(exc)
            if type(failed) is not type(exc):
                failed = exc
        raise failed

    def _settle(self, key: K, done: asyncio.Task[V]) -> None:
        self._fetches.pop(key, None)
        if not done.cancelled() and done.exception() is None:
            self._values[key] = done.result()


async def _awaited[V](fetch: Callable[[], Awaitable[V]]) -> V:
    return await fetch()


__all__ = ["KeyedCache"]
