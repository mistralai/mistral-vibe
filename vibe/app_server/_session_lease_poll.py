from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing, suppress
import contextvars
from dataclasses import dataclass
from pathlib import Path

from mistralai_vibe_local_harness.vibe._storage import sweep_session_leases
from vibe.app_server._process._posix_exit_descriptor import open_posix_exit_descriptor
from vibe.observability.logging import logger

# Polled, not watched: lease probes touch lease files and would wake every watcher.
_LEASE_POLL_S = 2.0


@dataclass(frozen=True, slots=True)
class LeaseHolder:
    process_id: int | None


type LeaseChanges = dict[str, LeaseHolder | None]
# None ends a subscription: the poll was closed.
type _FeedItem = LeaseChanges | Exception | None


class SharedSessionLeases:
    """One lease poll per storage root: each sweep holds the lock session opens wait on."""

    def __init__(self) -> None:
        self._feeds: dict[Path, _LeaseFeed] = {}

    async def watch(self, storage_root: Path) -> AsyncGenerator[LeaseChanges]:
        feed = self._feeds.get(storage_root)
        # A failed poll still listed while its subscribers unwind starts over.
        if feed is None or feed.failed:
            feed = self._feeds[storage_root] = _LeaseFeed(storage_root)
        queue = feed.subscribe()
        try:
            while True:
                item = await queue.get()
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            if feed.unsubscribe(queue) and self._feeds.get(storage_root) is feed:
                del self._feeds[storage_root]
                await feed.close()

    async def close(self) -> None:
        feeds = list(self._feeds.values())
        self._feeds.clear()
        for feed in feeds:
            await feed.close()


class _LeaseFeed:
    def __init__(self, storage_root: Path) -> None:
        self._held: dict[str, LeaseHolder] | None = None
        self._failure: Exception | None = None
        self._queues: list[asyncio.Queue[_FeedItem]] = []
        # Detached from the channel that happened to start it, which may close first.
        self._task = asyncio.create_task(
            self._run(storage_root), context=contextvars.Context()
        )

    @property
    def failed(self) -> bool:
        return self._failure is not None

    def subscribe(self) -> asyncio.Queue[_FeedItem]:
        queue: asyncio.Queue[_FeedItem] = asyncio.Queue()
        if self._failure is not None:
            queue.put_nowait(self._failure)
        elif self._held is not None:
            queue.put_nowait(dict[str, LeaseHolder | None](self._held))
        self._queues.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[_FeedItem]) -> bool:
        self._queues.remove(queue)
        return not self._queues

    async def close(self) -> None:
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        for queue in self._queues:
            queue.put_nowait(None)

    async def _run(self, storage_root: Path) -> None:
        try:
            async with aclosing(watch_session_leases(storage_root)) as leases:
                async for changes in leases:
                    held = {} if self._held is None else self._held
                    for session_id, holder in changes.items():
                        if holder is None:
                            held.pop(session_id, None)
                        else:
                            held[session_id] = holder
                    self._held = held
                    for queue in self._queues:
                        queue.put_nowait(changes)
        except Exception as exc:
            self._failure = exc
            for queue in self._queues:
                queue.put_nowait(exc)


async def watch_session_leases(
    storage_root: Path,
) -> AsyncGenerator[dict[str, LeaseHolder | None]]:
    wake = asyncio.Event()
    exits = _HolderExits(asyncio.get_running_loop(), lambda _session_ids: wake.set())
    try:
        failing = False
        try:
            held = await asyncio.to_thread(_read_held_leases, storage_root)
        except OSError:
            logger.warning("Session lease poll failed", exc_info=True)
            held = {}
            failing = True
        exits.follow(held)
        yield dict(held)
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), _LEASE_POLL_S)
            wake.clear()
            try:
                current = await asyncio.to_thread(_read_held_leases, storage_root)
            except OSError:
                if not failing:
                    logger.warning("Session lease poll failed", exc_info=True)
                failing = True
                continue
            failing = False
            changes = _lease_changes(held, current)
            held = current
            exits.follow(held)
            if changes:
                yield changes
    finally:
        exits.close()


def _read_held_leases(storage_root: Path) -> dict[str, LeaseHolder]:
    return {
        session_id: LeaseHolder(process_id)
        for session_id, process_id in sweep_session_leases(storage_root).items()
    }


def _lease_changes(
    previous: dict[str, LeaseHolder], current: dict[str, LeaseHolder]
) -> dict[str, LeaseHolder | None]:
    changes: dict[str, LeaseHolder | None] = {
        session_id: holder
        for session_id, holder in current.items()
        if previous.get(session_id) != holder
    }
    changes.update((session_id, None) for session_id in previous.keys() - current)
    return changes


class _HolderExits:
    def __init__(
        self, loop: asyncio.AbstractEventLoop, on_exit: Callable[[Iterable[str]], None]
    ) -> None:
        self._loop = loop
        self._on_exit = on_exit
        self._watched: dict[str, tuple[int, int, Callable[[], None]]] = {}
        self._vanished: dict[str, int] = {}

    def follow(self, held: dict[str, LeaseHolder]) -> None:
        for session_id, (pid, _descriptor, _close) in list(self._watched.items()):
            holder = held.get(session_id)
            if holder is None or holder.process_id != pid:
                self._stop(session_id)
        for session_id, pid in list(self._vanished.items()):
            holder = held.get(session_id)
            if holder is None or holder.process_id != pid:
                del self._vanished[session_id]
        for session_id, holder in held.items():
            pid = holder.process_id
            if (
                pid is None
                or session_id in self._watched
                or self._vanished.get(session_id) == pid
            ):
                continue
            self._watch(session_id, pid)

    def close(self) -> None:
        for session_id in list(self._watched):
            self._stop(session_id)

    def _watch(self, session_id: str, pid: int) -> None:
        try:
            watched = _process_exit_descriptor(pid)
        except ProcessLookupError:
            self._vanished[session_id] = pid
            self._on_exit([session_id])
            return
        except OSError:
            return
        if watched is None:
            return
        descriptor, close = watched
        try:
            self._loop.add_reader(descriptor, self._exited, session_id)
        except NotImplementedError:
            close()
            return
        self._watched[session_id] = (pid, descriptor, close)

    def _exited(self, session_id: str) -> None:
        self._stop(session_id)
        self._on_exit([session_id])

    def _stop(self, session_id: str) -> None:
        watched = self._watched.pop(session_id, None)
        if watched is None:
            return
        _pid, descriptor, close = watched
        self._loop.remove_reader(descriptor)
        close()


def _process_exit_descriptor(pid: int) -> tuple[int, Callable[[], None]] | None:
    watched = open_posix_exit_descriptor(pid, allow_linux_syscall_fallback=True)
    if watched is None:
        return None
    return watched.fd, watched.close
