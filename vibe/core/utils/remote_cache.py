"""A cache of one remote resource, shared by every session that reads it.

A session never waits on the network for a value it has seen before: it reads
the cached answer, and checking it starts a refresh in the background once the
answer is older than the resource's ``refresh_after_s``. Every reader shares
that refresh, so one request is in flight per key whatever the number of
sessions. A failed refresh is not retried before a delay that doubles with each
failure. A session reads the value held at its next turn boundary, and loads
it there when it differs from the one it was built from.

A cache is owned by a process service (see ``ProcessServices``), never by a
session or a channel: a multiplexed app server opens many of both.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
import contextlib
import contextvars
from dataclasses import dataclass
import time
from typing import Protocol, cast

from vibe.observability.logging import logger


@dataclass(frozen=True, slots=True)
class RefreshPolicy:
    refresh_after_s: float
    """Older than this, checking the value starts a background refresh."""
    max_age_s: float
    """Older than this, the value is never served."""
    retry_after_s: float
    """The wait after a first failure, doubled after each further one."""
    max_retry_after_s: float
    fetch_timeout_s: float
    """Bounds one fetch, its own retries included."""


@dataclass(frozen=True, slots=True)
class Cached[V]:
    value: V
    stored_at: float
    """Wall-clock seconds, so a copy on disk keeps its age across processes."""


class CacheStore[K, V](Protocol):
    """A resource's own persistence; both calls run off the event loop."""

    def load(self, key: K) -> Cached[V] | None: ...

    def save(self, key: K, entry: Cached[V]) -> None: ...


class RemoteFetchFailedError(Exception):
    """No value: the fetch failed, or failed recently and is not retried yet.

    ``cause`` is the caller's own copy of the fetch's error, safe to raise:
    raising the one the cache keeps would attach the caller's frames to it,
    and so keep the caller's session alive for as long as the backoff.
    """

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause) or type(cause).__name__)
        self.cause = cause


@dataclass(slots=True)
class _KeyState[V]:
    entry: Cached[V] | None = None
    loading: asyncio.Task[None] | None = None
    loaded: bool = False
    flight: asyncio.Task[Cached[V]] | None = None
    queued: asyncio.Task[Cached[V]] | None = None
    queued_backoff: bool = False
    # A refresh asked for failed: the value held may be outdated whatever its
    # age, so the next check fetches.
    doubted: bool = False
    failures: int = 0
    retry_at: float = 0.0
    error: Exception | None = None
    invalidated: bool = False
    # Set when a ``first`` call returned without a value (none held or the
    # held one expired, and the fetch failed or outlasted the wait). The next
    # value held then fires ``on_changed`` even if unchanged, so that caller
    # learns a value arrived.
    first_overdue: bool = False


class RemoteCache[K: Hashable, V]:
    """Keys tell entries apart by equality; a key may carry what a fetch needs
    (a credential) in fields left out of it.
    """

    def __init__(
        self,
        name: str,
        policy: RefreshPolicy,
        fetch: Callable[[K], Awaitable[V]],
        *,
        store: CacheStore[K, V],
        clock: Callable[[], float] = time.time,
        notify_on_cold_load: bool = False,
        accept_stored: Callable[[K, Cached[V]], bool] | None = None,
    ) -> None:
        self._name = name
        self._policy = policy
        self._fetch = fetch
        self._store = store
        self._clock = clock
        self._notify_on_cold_load = notify_on_cold_load
        self._accept_stored = accept_stored
        self._states: dict[K, _KeyState[V]] = {}
        self._tasks: set[asyncio.Task[object]] = set()
        self._change_listeners: list[Callable[[K], None]] = []
        self._adopt_listeners: list[Callable[[K], None]] = []
        self._evicted_at: dict[K, float] = {}

    def _track_task(self, task: asyncio.Task[object]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_adopted(self, callback: Callable[[K], None]) -> Callable[[], None]:
        self._adopt_listeners.append(callback)

        def unsubscribe() -> None:
            if callback in self._adopt_listeners:
                self._adopt_listeners.remove(callback)

        return unsubscribe

    def cached_items(self) -> list[tuple[K, Cached[V]]]:
        items: list[tuple[K, Cached[V]]] = []
        for key, state in list(self._states.items()):
            entry = self._servable(state)
            if entry is not None:
                items.append((key, entry))
        return items

    def on_changed(self, callback: Callable[[K], None]) -> Callable[[], None]:
        """Be told when a key's held value changes: after a refresh, or when
        another process's newer copy is adopted. Fires once per changed value,
        and never for an unchanged re-save or the first value held, except
        after a ``first`` call returned without a value: the next value held
        then fires, even if unchanged, because that caller has not seen it.

        Every listener is told; the returned function stops telling this one.
        """
        self._change_listeners.append(callback)

        def unsubscribe() -> None:
            if callback in self._change_listeners:
                self._change_listeners.remove(callback)

        return unsubscribe

    def cached(self, key: K) -> Cached[V] | None:
        """The value held in memory, without starting anything."""
        state = self._states.get(key)
        return self._servable(state) if state is not None else None

    async def load(self, key: K) -> Cached[V] | None:
        """``cached``, reading the copy on disk the first time a key is used."""
        state = self._state(key)
        if state.loaded:
            return self._servable(state)
        # Shared, so a second caller does not take the cache for empty while
        # the first is still reading the disk. In a context of its own, and
        # let go once done, as a fetch is: it outlives the session that started it.
        if state.loading is None:
            loading = asyncio.create_task(
                self._load_once(key, state),
                name=f"vibe-load-{self._name}",
                context=contextvars.Context(),
            )
            self._track_task(loading)
            state.loading = loading

            def settle(task: asyncio.Task[None]) -> None:
                if state.loading is task:
                    state.loading = None
                    state.loaded = not task.cancelled()

            loading.add_done_callback(settle)
        await asyncio.shield(state.loading)
        return self._servable(state)

    def check(self, key: K, *, refresh_after_s: float | None = None) -> None:
        """Start a refresh when the value is old or missing; never waits.

        ``refresh_after_s``, when shorter than the policy's, is the age at
        which this caller takes the value for old: one it knows may be out of
        date sooner.
        """
        state = self._state(key)
        entry = self._servable(state)
        if state.flight is not None or self._clock() < state.retry_at:
            return
        if (
            entry is None
            or state.doubted
            or self._stale(entry, refresh_after_s=refresh_after_s)
        ):
            self._start(
                key, state, force=state.doubted, refresh_after_s=refresh_after_s
            )

    async def settled(self, key: K, *, timeout_s: float) -> bool:
        """Wait, at most ``timeout_s``, for the refresh in flight to end,
        whatever its outcome; returns whether a refresh was in flight.
        """
        state = self._states.get(key)
        flight = state.flight if state is not None else None
        if flight is None:
            return False
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(flight), timeout_s)
        return True

    async def first(self, key: K, *, timeout_s: float) -> Cached[V] | None:
        """The cached value, or, with none, the first fetch's.

        Starts a refresh when the cached value is old. ``None`` when the first
        fetch outlasts ``timeout_s``: it carries on in the background. Raises
        ``RemoteFetchFailedError`` when it fails, or failed recently, rather
        than wait out a fetch known not to answer. After a timeout or a
        failure, ``on_changed`` listeners are told when a value later lands.
        """
        if (entry := await self.load(key)) is not None:
            self.check(key)
            return entry
        try:
            flight = self._flight(key)
            return await _joined(asyncio.wait_for(asyncio.shield(flight), timeout_s))
        except TimeoutError:
            self._went_on_without(key)
            return None
        except Exception:
            self._went_on_without(key)
            raise

    def _went_on_without(self, key: K) -> None:
        state = self._states.get(key)
        if state is not None and self._servable(state) is None:
            state.first_overdue = True

    async def refresh(self, key: K, *, backoff: bool = True) -> Cached[V]:
        """Fetch now, whatever the value's age or a recent failure.

        A fetch in flight may have asked the server before what the caller
        reports changed, or answer from another process's copy without
        asking: it is let finish and followed by one, which every caller
        arriving meanwhile shares. Without ``backoff``, a failure leaves the
        next call free to retry at once, unless a caller sharing the fetch
        asked for one.
        """
        state = self._state(key)
        if state.flight is None:
            self._start(key, state, force=True, backoff=backoff)
            assert state.flight is not None
            return await _joined(asyncio.shield(state.flight))
        if state.queued is None:
            state.queued_backoff = backoff
            queued = asyncio.create_task(
                self._after_flight(key, state),
                name=f"vibe-refresh-{self._name}",
                context=contextvars.Context(),
            )
            self._track_task(queued)
            state.queued = queued

            def settle(task: asyncio.Task[Cached[V]]) -> None:
                if state.queued is task:
                    state.queued = None
                if not task.cancelled():
                    task.exception()

            queued.add_done_callback(settle)
        else:
            state.queued_backoff = state.queued_backoff or backoff
        return await _joined(asyncio.shield(state.queued))

    async def _after_flight(self, key: K, state: _KeyState[V]) -> Cached[V]:
        # A check() during the wait can start another background one.
        while state.flight is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(state.flight)
        state.queued = None
        if state.invalidated or self._states.get(key) is not state:
            raise RemoteFetchFailedError(RuntimeError("Cache entry invalidated"))
        return await self._start(key, state, force=True, backoff=state.queued_backoff)

    def invalidate(self, predicate: Callable[[K], bool]) -> None:
        now = self._clock()
        for key in [k for k in list(self._states) if predicate(k)]:
            state = self._states.pop(key)
            state.invalidated = True
            self._evicted_at[key] = now

    def failure(self, key: K) -> Exception | None:
        """Why the last fetch of ``key`` failed, while it is not retried yet."""
        state = self._states.get(key)
        if state is None or self._clock() >= state.retry_at or state.error is None:
            return None
        return copy_error(state.error)

    def followed(self, key: K) -> Followed[K, V]:
        """``key``'s value, as a session's ``RemoteFollower`` follows it."""
        return Followed(self, key)

    async def close(self) -> None:
        """Cancel the fetches in flight and forget every value."""
        for state in self._states.values():
            state.invalidated = True
        self._states.clear()
        self._evicted_at.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _state(self, key: K) -> _KeyState[V]:
        state = self._states.get(key)
        if state is None:
            state = self._states[key] = _KeyState()
        return state

    def _servable(self, state: _KeyState[V]) -> Cached[V] | None:
        entry = state.entry
        if (
            entry is not None
            and self._clock() - entry.stored_at >= self._policy.max_age_s
        ):
            return None
        return entry

    def _stale(self, entry: Cached[V], *, refresh_after_s: float | None = None) -> bool:
        after_s = self._policy.refresh_after_s
        if refresh_after_s is not None:
            after_s = min(after_s, refresh_after_s)
        return self._clock() - entry.stored_at >= after_s

    def _flight(self, key: K) -> asyncio.Task[Cached[V]]:
        state = self._state(key)
        if state.flight is not None:
            return state.flight
        if self._clock() < state.retry_at:
            assert state.error is not None
            raise RemoteFetchFailedError(copy_error(state.error))
        return self._start(key, state, force=False)

    def _start(
        self,
        key: K,
        state: _KeyState[V],
        *,
        force: bool,
        backoff: bool = True,
        refresh_after_s: float | None = None,
    ) -> asyncio.Task[Cached[V]]:
        # In a context of its own: one copied from the session that happened
        # to start it would keep that session alive as long as the fetch runs.
        flight = asyncio.create_task(
            self._run(
                key,
                state,
                force=force,
                backoff=backoff,
                refresh_after_s=refresh_after_s,
            ),
            name=f"vibe-refresh-{self._name}",
            context=contextvars.Context(),
        )
        self._track_task(flight)
        state.flight = flight

        def settle(task: asyncio.Task[Cached[V]]) -> None:
            # Let go of the task: its result is held as the entry, and its
            # error's traceback would keep its callers' frames alive.
            if state.flight is task:
                state.flight = None
            if not task.cancelled():
                task.exception()

        flight.add_done_callback(settle)
        return flight

    async def _run(
        self,
        key: K,
        state: _KeyState[V],
        *,
        force: bool,
        backoff: bool,
        refresh_after_s: float | None = None,
    ) -> Cached[V]:
        if not force:
            # Another process may have refreshed it: its copy saves a request.
            await self._load_once(key, state)
            if state.invalidated or self._states.get(key) is not state:
                raise RemoteFetchFailedError(RuntimeError("Cache entry invalidated"))
            if state.entry is not None and not self._stale(
                state.entry, refresh_after_s=refresh_after_s
            ):
                return state.entry
        if state.invalidated or self._states.get(key) is not state:
            raise RemoteFetchFailedError(RuntimeError("Cache entry invalidated"))
        failed: Exception | None = None
        value: V | None = None
        try:
            async with asyncio.timeout(self._policy.fetch_timeout_s):
                value = await self._fetch(key)
        except Exception as exc:
            # Only a copy leaves this block: the error itself holds the frames
            # it was raised through, the fetch's and its first caller's.
            failed = copy_error(exc)
        if failed is not None:
            if state.invalidated or self._states.get(key) is not state:
                raise RemoteFetchFailedError(failed)
            if force:
                state.doubted = True
            if backoff:
                state.failures += 1
                state.retry_at = self._clock() + min(
                    self._policy.retry_after_s * 2 ** (state.failures - 1),
                    self._policy.max_retry_after_s,
                )
                state.error = failed
            logger.info(
                "%s refresh failed (attempt %d): %s",
                self._name,
                state.failures if backoff else state.failures + 1,
                str(failed) or type(failed).__name__,
            )
            raise RemoteFetchFailedError(failed)
        entry = Cached(value=cast("V", value), stored_at=self._clock())
        if state.invalidated or self._states.get(key) is not state:
            return entry
        state.doubted = False
        state.failures = 0
        state.retry_at = 0.0
        state.error = None

        def save_if_current() -> None:
            if state.invalidated:
                return
            self._store.save(key, entry)

        try:
            await asyncio.to_thread(save_if_current)
        except Exception:
            logger.warning("%s cache write failed", self._name, exc_info=True)
        if state.invalidated or self._states.get(key) is not state:
            return entry
        self._evicted_at.pop(key, None)
        self._adopt(key, state, entry)
        return entry

    async def _load_once(self, key: K, state: _KeyState[V]) -> None:
        try:
            stored = await asyncio.to_thread(self._store.load, key)
        except Exception:
            logger.debug("%s cache read failed", self._name, exc_info=True)
            return
        if state.invalidated or self._states.get(key) is not state:
            return
        if stored is None:
            return
        evicted_at = self._evicted_at.get(key)
        if evicted_at is not None and stored.stored_at <= evicted_at:
            return
        if self._accept_stored is not None and not self._accept_stored(key, stored):
            return
        if state.entry is None or stored.stored_at > state.entry.stored_at:
            self._adopt(
                key,
                state,
                stored,
                notify_adopted=self._notify_on_cold_load or state.entry is not None,
            )

    def _adopt(
        self,
        key: K,
        state: _KeyState[V],
        entry: Cached[V],
        *,
        notify_adopted: bool = True,
    ) -> None:
        previous = state.entry
        state.entry = entry
        if notify_adopted:
            for listener in tuple(self._adopt_listeners):
                try:
                    listener(key)
                except Exception:
                    logger.debug("%s adopt listener failed", self._name, exc_info=True)
        overdue, state.first_overdue = state.first_overdue, False
        if overdue or (previous is not None and entry.value != previous.value):
            self._notify_changed(key)

    def _notify_changed(self, key: K) -> None:
        for listener in tuple(self._change_listeners):
            try:
                listener(key)
            except Exception:
                logger.debug("%s change listener failed", self._name, exc_info=True)


@dataclass(frozen=True, slots=True)
class Followed[K: Hashable, V]:
    """One key of a ``RemoteCache``, as a ``RemoteFollower`` follows it."""

    _cache: RemoteCache[K, V]
    _key: K

    def held(self) -> V | None:
        entry = self._cache.cached(self._key)
        return entry.value if entry is not None else None

    def check(self) -> None:
        self._cache.check(self._key)


async def _joined[T](awaitable: Awaitable[T]) -> T:
    """Await a shared fetch, raising a failure of this caller's own.

    Every caller of one fetch is handed the same error object, and raising it
    adds the caller's frames to it: a copy keeps each session's frames off an
    error the others, and the backoff, still hold.
    """
    try:
        return await awaitable
    except RemoteFetchFailedError as exc:
        # Raising it here put this caller's frames on the shared error.
        exc.__traceback__ = None
        cause = copy_error(exc.cause)
    # Do not bind the new error to a name: its traceback holds this frame,
    # so a local would form a cycle pinning the caller until a gc pass.
    raise RemoteFetchFailedError(cause)


def copy_error(exc: Exception) -> Exception:
    """``exc``'s type, arguments and attributes, without its traceback."""
    message = str(exc)
    try:
        copy = type(exc).__new__(type(exc), *exc.args)
        _restore(copy, exc)
        if str(copy) != message:
            # A type whose message __init__ sets (UnicodeEncodeError).
            type(exc).__init__(copy, *exc.args)
            _restore(copy, exc)
    except Exception:
        copy = None
    if copy is None or str(copy) != message:
        # A type built from more than its args (pydantic's ValidationError).
        return RuntimeError(f"{type(exc).__name__}: {message}")
    return copy


def _restore(copy: Exception, exc: Exception) -> None:
    copy.args = exc.args
    copy.__dict__.update(getattr(exc, "__dict__", {}))
    if isinstance(exc, OSError) and isinstance(copy, OSError):
        # Kept out of args, yet part of the message.
        if exc.filename is not None:
            copy.filename = exc.filename
        if exc.filename2 is not None:
            copy.filename2 = exc.filename2


__all__ = [
    "CacheStore",
    "Cached",
    "Followed",
    "RefreshPolicy",
    "RemoteCache",
    "RemoteFetchFailedError",
    "copy_error",
]
