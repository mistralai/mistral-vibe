from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
import contextvars
import math
import time

from vibe.core.utils.remote_cache import copy_error


class KeyedCache[K: Hashable, V]:
    """One fetch in flight per key, its value kept ``ttl`` seconds once done; failures are not kept."""

    def __init__(
        self,
        ttl: float = math.inf,
        *,
        maxsize: int = 256,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._maxsize = maxsize
        self._clock = clock
        self._values: OrderedDict[K, tuple[V, float]] = OrderedDict()
        self._fetches: dict[K, asyncio.Task[tuple[V, float]]] = {}

    def __len__(self) -> int:
        self._prune_expired()
        return len(self._values)

    def _prune_expired(self) -> None:
        now = self._clock()
        for key in [
            k for k, (_, expires_at) in self._values.items() if now >= expires_at
        ]:
            del self._values[key]

    async def get(self, key: K, fetch: Callable[[], Awaitable[V]]) -> V:
        async def fetch_with_default_ttl() -> tuple[V, float]:
            return (await fetch(), self._ttl)

        return await self.get_with_ttl(key, fetch_with_default_ttl)

    async def get_with_ttl(
        self, key: K, fetch: Callable[[], Awaitable[tuple[V, float]]]
    ) -> V:
        entry = self._values.get(key)
        if entry is not None:
            value, expires_at = entry
            if self._clock() < expires_at:
                self._values.move_to_end(key)
                return value
            del self._values[key]
        task = self._fetches.get(key)
        if task is None:
            # In a context of its own, as RemoteCache's: it outlives the session that started it.
            task = self._fetches[key] = asyncio.create_task(
                _awaited(fetch), context=contextvars.Context()
            )
            task.add_done_callback(lambda done: self._settle(key, done))
        try:
            # A caller cancelled leaves the fetch to the others waiting on it.
            value, _ttl = await asyncio.shield(task)
            return value
        except Exception as exc:
            # Every waiter gets the same error: each raises its own copy.
            exc.__traceback__ = None
            failed = copy_error(exc)
            if type(failed) is not type(exc):
                failed = exc
        raise failed

    def set(self, key: K, value: V, *, ttl: float | None = None) -> None:
        """Store *value* for *key* immediately (e.g. from a live read)."""
        effective_ttl = self._ttl if ttl is None else ttl
        self._fetches.pop(key, None)
        if effective_ttl <= 0:
            self._values.pop(key, None)
            return
        expires_at = (
            math.inf if math.isinf(effective_ttl) else self._clock() + effective_ttl
        )
        self._values[key] = (value, expires_at)
        self._values.move_to_end(key)
        while len(self._values) > self._maxsize:
            self._values.popitem(last=False)

    def invalidate(self, predicate: Callable[[K], bool]) -> None:
        for key in [k for k in list(self._values) if predicate(k)]:
            self._values.pop(key, None)
        for key in [k for k in list(self._fetches) if predicate(k)]:
            self._fetches.pop(key, None)

    def _settle(self, key: K, done: asyncio.Task[tuple[V, float]]) -> None:
        if not done.cancelled():
            done.exception()
        if self._fetches.get(key) is not done:
            return
        del self._fetches[key]
        if not done.cancelled() and done.exception() is None:
            value, ttl = done.result()
            if ttl <= 0:
                return
            expires_at = math.inf if math.isinf(ttl) else self._clock() + ttl
            self._values[key] = (value, expires_at)
            self._values.move_to_end(key)
            while len(self._values) > self._maxsize:
                self._values.popitem(last=False)


async def _awaited[V](fetch: Callable[[], Awaitable[V]]) -> V:
    return await fetch()


__all__ = ["KeyedCache"]
