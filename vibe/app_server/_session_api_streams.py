"""Follow a root Session's Session API stream and its subagents' streams as one.

``SessionApiStreams`` merges the stream of the root Session and of each of its
subagents into one sequence of batches, and remembers which event IDs the
adapter has published, so a command's reply can wait for the event its
response names. Event IDs are opaque: they are only ever compared for
equality, never parsed or ordered.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, cast

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ListPageRequest,
    PageRequest,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    CallbacksTreeParams,
    CallbacksTreeResponse,
    EventsReadParams,
    SessionReadParams,
    SessionReadResponse,
    SubagentSession,
    SubagentsListParams,
    SubagentsListResponse,
)
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    StreamBatch,
    VibeSessionReadResponse,
)
from vibe.app_server._subagent_runs import is_idle_session_status

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe._session_api_transport import (
        LocalSessionApiTransport,
    )
    from vibe.app_server._target_session_transport import TargetSessionApiTransport

logger = logging.getLogger(__name__)

REMEMBERED_EVENT_IDS = 10_000
"""How many of the most recent published event IDs are kept per Session."""

_ALL = PageRequest(limit=1_000_000, direction="forward")
_LATEST_TURN = PageRequest(limit=1, direction="backward")

type SessionRead = tuple[SessionReadResponse, VibeSessionReadResponse]


@dataclass(frozen=True, slots=True)
class SessionBatch:
    session_id: str
    batch: StreamBatch


@dataclass(frozen=True, slots=True)
class _StreamEnded:
    session_id: str
    error: BaseException | None
    task: asyncio.Task[None] | None = None


class SessionApiStreams:
    """Follow one root Session's stream and its subagents' streams as one sequence.

    ``strict`` makes a subagent's failure the sequence's failure: a subagent
    that cannot be listed, read or followed raises, as the root's stream does,
    so a caller that must see every subagent reads the Session again.
    """

    def __init__(
        self,
        transport: LocalSessionApiTransport | TargetSessionApiTransport,
        *,
        strict: bool = False,
        follow_children: bool = True,
        include_child_history: bool = True,
        on_child_error: Callable[[], None] | None = None,
        on_listed: Callable[[Sequence[SubagentSession]], None] | None = None,
        on_skipped: Callable[[Sequence[SubagentSession]], None] | None = None,
        has_pending_child_work: Callable[[str], bool] | None = None,
    ) -> None:
        self._transport = transport
        self._strict = strict
        self._follow_children = follow_children
        self._include_child_history = include_child_history
        self._on_child_error = on_child_error
        self._on_listed = on_listed
        self._on_skipped = on_skipped
        self._has_pending_child_work = has_pending_child_work
        self._root_id = transport.session_id
        self._queue: asyncio.Queue[SessionBatch | _StreamEnded | None] = asyncio.Queue()
        self._followers: dict[str, asyncio.Task[None]] = {}
        self._closing_followers: dict[str, asyncio.Task[None]] = {}
        self._queued_batches: dict[str, int] = {}
        self._listed_subagents: dict[str, SubagentSession] = {}
        self._seen_subagents: set[str] | None = None
        self._retry_children: set[str] = set()
        self._child_reads: dict[str, SessionRead] = {}
        self._opened_children: set[str] = set()
        self._pending_children: set[str] = set()
        self._observed: dict[str, dict[str, None]] = {}
        self._ended: set[str] = set()
        self._stopped = False
        self._changed = asyncio.Event()

    @property
    def follow_children(self) -> bool:
        return self._follow_children

    @property
    def include_child_history(self) -> bool:
        return self._include_child_history

    def configure_children(self, *, follow: bool, include_history: bool) -> None:
        self._follow_children = follow
        self._include_child_history = include_history

    async def start(self, after_event_id: str) -> None:
        """Open the root's stream after the bookmark of the root's read.

        When ``follow_children`` is true, also lists the root's subagents
        (``app_server/subagents/list``), reads each one with
        ``transport.read_with_extensions`` and opens its stream after that
        read's bookmark. Callers consume those reads with ``take_child_reads``
        so they are not retained. A subagent that cannot be read is logged and
        skipped, and so is the whole list when it cannot be read: the root
        still opens without its subagents. With ``strict``, either failure is
        raised instead.
        """
        self._follow(self._root_id, after_event_id)
        if not self._follow_children:
            return
        try:
            child_ids = await self.active_subagents()
        except Exception:
            if self._strict:
                raise
            self._record_child_error()
            logger.warning(
                "Could not list the subagents of Session %s",
                self._root_id,
                exc_info=True,
            )
            return
        for child_id in child_ids:
            try:
                read = await self.add_child(child_id)
            except Exception:
                if self._strict:
                    raise
                self._record_child_error()
                logger.warning(
                    "Could not open subagent Session %s", child_id, exc_info=True
                )
            else:
                if read is not None:
                    self._child_reads[child_id] = read

    async def active_subagents(self, *, include_new: bool = False) -> list[str]:
        """Subagents to read and follow now; idle ones without open callbacks wait."""
        listed = await self.list_subagents()
        if self._seen_subagents is None:
            self._seen_subagents = set(listed)
        elif include_new:
            self._retry_children.update(
                set(listed) - self._seen_subagents - self._opened_children
            )
        self._seen_subagents.update(listed)
        pending = self._has_pending_child_work
        idle = [
            cid
            for cid in listed
            if cid not in self._opened_children
            and cid not in self._retry_children
            and (item := self._listed_subagents.get(cid)) is not None
            and is_idle_session_status(item.session.status)
            and not (pending is not None and pending(cid))
        ]
        owners = await self._open_callback_owners() if idle else set()
        skipped_ids = (
            set() if owners is None else set(idle) - owners - self._opened_children
        )
        if self._on_skipped is not None and skipped_ids:
            self._on_skipped([
                self._listed_subagents[cid] for cid in listed if cid in skipped_ids
            ])
        return [cid for cid in listed if cid not in skipped_ids]

    async def unfollowed_children(self) -> list[str]:
        """Active or newly listed subagents not followed yet."""
        return [
            child_id
            for child_id in await self.active_subagents(include_new=True)
            if child_id not in self._opened_children
        ]

    def child_reads(self) -> dict[str, SessionRead]:
        """The unread initial reads of subagents opened by ``start``."""
        return dict(self._child_reads)

    def take_child_reads(self) -> dict[str, SessionRead]:
        reads = self._child_reads
        self._child_reads = {}
        return reads

    async def list_subagents(self) -> list[str]:
        return await self._list_subagents()

    async def add_child(
        self,
        session_id: str,
        adopt: Callable[[SessionRead], Awaitable[None]] | None = None,
        *,
        follow: bool = True,
    ) -> SessionRead | None:
        """Read one subagent, once (and optionally open its stream); None when already open.

        ``adopt`` takes the read before the stream opens. When the read or
        ``adopt`` raises, the subagent is neither followed nor open, so a later
        call reads it again.
        """
        if self._stopped or session_id in self._opened_children:
            return None
        self._opened_children.add(session_id)
        was_ended = session_id in self._ended
        self._ended.discard(session_id)

        def _abort() -> None:
            self._opened_children.discard(session_id)
            if was_ended and session_id not in self._followers:
                self._ended.add(session_id)
                self._notify()

        params = (
            SessionReadParams(session_id=session_id, history=_ALL, turns=_LATEST_TURN)
            if self._include_child_history
            else SessionReadParams(session_id=session_id)
        )
        try:
            if (closing := self._closing_followers.get(session_id)) is not None:
                await self._finish_follower(closing)
            if self._stopped:
                _abort()
                return None
            read = await self._transport.read_with_extensions(params)
            if self._stopped:
                _abort()
                return None
            if adopt is not None:
                await adopt(read)
        except BaseException as exc:
            _abort()
            if isinstance(exc, Exception):
                self._retry_children.add(session_id)
            raise
        if self._stopped:
            _abort()
            return None
        if self._seen_subagents is not None:
            self._seen_subagents.add(session_id)
        self._ended.discard(session_id)
        if follow:
            self._retry_children.discard(session_id)
            self._follow(session_id, read[0].last_event_id)
        else:
            self._pending_children.add(session_id)
        return read

    def start_child(self, session_id: str, after_event_id: str) -> None:
        self._pending_children.discard(session_id)
        if (
            self._stopped
            or session_id not in self._opened_children
            or session_id in self._followers
        ):
            return
        self._retry_children.discard(session_id)
        self._ended.discard(session_id)
        self._follow(session_id, after_event_id)

    def release_child(self, session_id: str) -> bool:
        if session_id not in self._pending_children:
            return False
        self._pending_children.discard(session_id)
        self._opened_children.discard(session_id)
        self._retry_children.add(session_id)
        return True

    def is_following(self, session_id: str) -> bool:
        """Whether this sequence still has a follower for the Session."""
        return not self._stopped and session_id in self._followers

    def has_queued_batches(self, session_id: str) -> bool:
        """Whether ``session_id`` has unread batches queued for its active stream."""
        return self._queued_batches.get(session_id, 0) > 0

    def _enqueue_batch(self, batch: SessionBatch) -> None:
        sid = batch.session_id
        self._queued_batches[sid] = self._queued_batches.get(sid, 0) + 1
        self._queue.put_nowait(batch)

    def detach_child(self, child_id: str) -> Callable[[], Awaitable[None]] | None:
        """Stop following an idle subagent and return a finisher to await its close."""
        if (
            child_id == self._root_id
            or self.has_queued_batches(child_id)
            or child_id in self._pending_children
            or child_id in self._retry_children
        ):
            return None
        if (task := self._followers.get(child_id)) is None and not (
            child_id in self._opened_children and child_id in self._ended
        ):
            return None
        if task is not None:
            self._followers.pop(child_id, None)
            self._closing_followers[child_id] = task
            task.add_done_callback(
                lambda done: (
                    self._closing_followers.pop(child_id, None)
                    if self._closing_followers.get(child_id) is done
                    else None
                )
            )
            if not task.cancelling():
                task.cancel()
        self._opened_children.discard(child_id)
        self._child_reads.pop(child_id, None)
        self._observed.pop(child_id, None)
        if self._seen_subagents is not None:
            self._seen_subagents.add(child_id)
        self._ended.add(child_id)
        self._notify()
        return lambda: self._finish_follower(task)

    async def _finish_follower(self, task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        current = asyncio.current_task()
        cancels_before = current.cancelling() if current is not None else 0
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done() or (
                current is not None and current.cancelling() > cancels_before
            ):
                raise

    async def __aiter__(self) -> AsyncIterator[SessionBatch]:
        """Every batch of every followed Session, in the order each arrives.

        Batches of one Session keep their order. Ends when the root's stream
        ends or ``close`` is called; a failure of the root's stream is raised.
        A child stream that ends or fails is logged and dropped; with
        ``strict``, a child's failure is raised too.
        """
        while (item := await self._queue.get()) is not None:
            if isinstance(item, SessionBatch):
                sid = item.session_id
                if (remaining := self._queued_batches.get(sid, 0) - 1) > 0:
                    self._queued_batches[sid] = remaining
                else:
                    self._queued_batches.pop(sid, None)
                yield item
                continue
            if (
                item.task is not None
                and item.session_id != self._root_id
                and self._followers.get(item.session_id) is not item.task
            ):
                continue
            self._end(item)
            if item.session_id != self._root_id:
                if self._strict and item.error is not None:
                    self._stop()
                    raise item.error
                continue
            self._stop()
            if item.error is not None:
                raise item.error
            return

    def add(self, batch: SessionBatch) -> None:
        """Queue an app server batch after the batches already read."""
        self._enqueue_batch(batch)

    def observed(self, session_id: str, event_ids: Sequence[str]) -> None:
        """Mark these IDs as published by the adapter, after it emitted their batch."""
        remembered = self._observed.setdefault(session_id, {})
        for event_id in event_ids:
            remembered[event_id] = None
        while len(remembered) > REMEMBERED_EVENT_IDS:
            del remembered[next(iter(remembered))]
        self._notify()

    def mark_baseline(self, session_id: str, event_id: str) -> None:
        """Mark a read's bookmark as already seen (it is in the read's state)."""
        self.observed(session_id, [event_id])

    def is_observed(self, session_id: str, event_id: str) -> bool:
        """Whether ``event_id`` was marked observed or as a baseline (and is still remembered)."""
        return event_id in self._observed.get(session_id, {})

    async def wait_observed(self, session_id: str, event_id: str) -> None:
        """Return once ``event_id`` was marked observed or as a baseline, or once
        following that Session stopped (its stream ended or ``close`` was called).
        """
        while not (
            self.is_observed(session_id, event_id)
            or self._stopped
            or session_id in self._ended
        ):
            await self._changed.wait()

    async def close(self) -> None:
        self._stop()
        self._child_reads.clear()
        self._pending_children.clear()
        followers = list(self._followers.items())
        closing = list(self._closing_followers.values())
        for task in (*(t for _, t in followers), *closing):
            if not task.cancelling():
                task.cancel()
        try:
            for session_id, task in followers:
                try:
                    await self._finish_follower(task)
                finally:
                    if task.done():
                        self._followers.pop(session_id, None)
            for task in closing:
                await self._finish_follower(task)
        finally:
            self._queue.put_nowait(None)

    def _follow(self, session_id: str, after_event_id: str) -> None:
        self._followers[session_id] = asyncio.create_task(
            self._pump(session_id, after_event_id),
            name=f"session-api-stream-{session_id}",
        )

    async def _pump(self, session_id: str, after_event_id: str) -> None:
        task = asyncio.current_task()
        stream = cast(
            AsyncGenerator[StreamBatch],
            self._transport.read_stream(
                EventsReadParams(session_id=session_id, after_event_id=after_event_id)
            ),
        )
        error: BaseException | None = None
        try:
            async with aclosing(stream):
                async for batch in stream:
                    if (
                        session_id != self._root_id
                        and self._followers.get(session_id) is not task
                    ):
                        return
                    self._enqueue_batch(SessionBatch(session_id, batch))
        except Exception as exc:
            error = exc
        if session_id == self._root_id or self._followers.get(session_id) is task:
            self._queue.put_nowait(_StreamEnded(session_id, error, task))

    async def _list_subagents(self) -> list[str]:
        items: list[SubagentSession] = []
        cursor: str | None = None
        while True:
            response = await self._transport.request(
                "app_server/subagents/list",
                SubagentsListParams(
                    parent_session_id=self._root_id, page=ListPageRequest(cursor=cursor)
                ),
                SubagentsListResponse,
            )
            items.extend(response.items)
            cursor = response.next_cursor
            if cursor is None:
                self._listed_subagents = {item.session.id: item for item in items}
                if self._on_listed is not None:
                    self._on_listed(items)
                return [item.session.id for item in items]

    async def _open_callback_owners(self) -> set[str] | None:
        try:
            response = await self._transport.request(
                "app_server/session/callbacks/tree",
                CallbacksTreeParams(session_id=self._root_id),
                CallbacksTreeResponse,
            )
        except Exception:
            if self._strict:
                raise
            logger.warning(
                "callbacks/tree failed for %s; following all",
                self._root_id,
                exc_info=True,
            )
            return None
        return {item.session_id for item in response.callbacks}

    def _end(self, ended: _StreamEnded) -> None:
        """Drop a Session whose stream ended; its waiters stop waiting."""
        self._followers.pop(ended.session_id, None)
        if ended.session_id != self._root_id:
            if ended.error is not None:
                self._opened_children.discard(ended.session_id)
                self._retry_children.add(ended.session_id)
                self._record_child_error()
            logger.warning(
                "Stopped following subagent Session %s",
                ended.session_id,
                exc_info=ended.error,
            )
        self._ended.add(ended.session_id)
        self._notify()

    def _record_child_error(self) -> None:
        if self._on_child_error is not None:
            self._on_child_error()

    def _stop(self) -> None:
        self._stopped = True
        self._notify()

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()


__all__ = ["REMEMBERED_EVENT_IDS", "SessionApiStreams", "SessionBatch", "SessionRead"]
