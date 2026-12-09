"""One connection's ``session/lease/subscribe``: the sessions whose lease a
process holds, then each change.

On the shared app server every session its connections hold has the server's
own lease, so each holder also carries the client of the connection holding it
(``leaseHolder.client``), when that is another connection than the
subscriber's. Its peers passed the access checks, so they are the same user's
processes. A connection taking or letting go of a session updates the label
without a lease change.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, suppress
from typing import Protocol

from vibe.app_server._dispatch import DispatchResult
from vibe.app_server._session_backend_port import SessionBackendHostLeaseWatch
from vibe.app_server._session_ownership import HolderLabel
from vibe.app_server.protocol import (
    ProtocolModel,
    SessionHolderClient,
    SessionLeaseEnded,
    SessionLeaseHolder,
    SessionLeaseSubscribeResponse,
    SessionLeaseUpdate,
)
from vibe.observability.logging import logger

type SendNotification = Callable[[str, ProtocolModel], Awaitable[None]]
type Leases = dict[str, SessionLeaseHolder | None]
type LeaseChanges = AsyncGenerator[Leases]


class SessionHolds(Protocol):
    """Which connection of the process holds each session: the shared app
    server's ``OpenSessions``.
    """

    async def holder_label(
        self, session_id: str, *, asker: object
    ) -> HolderLabel | None: ...

    def on_hold_changed(
        self, listener: Callable[[str], None]
    ) -> Callable[[], None]: ...


class SessionLeaseSubscription:
    def __init__(self, send_notification: SendNotification) -> None:
        self._send_notification = send_notification
        self._task: asyncio.Task[None] | None = None
        self._subscribing = asyncio.Lock()

    async def subscribe(
        self,
        host: SessionBackendHostLeaseWatch,
        holds: SessionHolds | None = None,
        *,
        asker: object = None,
    ) -> DispatchResult:
        """``holds``, on the shared app server only, labels each session
        another connection than ``asker`` holds.
        """
        async with self._subscribing:
            for task in self.take():
                task.cancel()
            labels = None if holds is None else _Labels(holds, asker)
            leases = host.watch_leases()
            try:
                held = await anext(leases)
                if labels is not None:
                    held = {
                        session_id: await labels.label(session_id, holder)
                        for session_id, holder in held.items()
                    }
            except BaseException:
                if labels is not None:
                    labels.close()
                await leases.aclose()
                raise
            written: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(self._publish(leases, written, labels))
            if labels is not None:
                # Also when the task is cancelled before it first runs.
                task.add_done_callback(lambda _task: labels.close())
            self._task = task
            task.add_done_callback(self._finished)
        return DispatchResult(
            SessionLeaseSubscribeResponse(
                held=[
                    SessionLeaseUpdate(session_id=session_id, lease_holder=holder)
                    for session_id, holder in sorted(held.items())
                ]
            ),
            after_response=lambda: _settle(written, True),
            on_response_abandoned=lambda: _settle(written, False),
        )

    def take(self) -> list[asyncio.Task[None]]:
        task = self._task
        self._task = None
        return [] if task is None else [task]

    async def _publish(
        self,
        leases: LeaseChanges,
        written: asyncio.Future[bool],
        labels: _Labels | None,
    ) -> None:
        async with aclosing(leases):
            try:
                if not await written:
                    return
                if labels is None:
                    async for changes in leases:
                        for session_id, holder in changes.items():
                            await self._send(session_id, holder)
                else:
                    await self._publish_labelled(leases, labels)
            except Exception:
                logger.warning("Session lease subscription stopped", exc_info=True)
                with suppress(Exception):
                    await self._send_notification(
                        "session/lease/ended", SessionLeaseEnded()
                    )

    async def _publish_labelled(self, leases: LeaseChanges, labels: _Labels) -> None:
        reader = asyncio.create_task(labels.read(leases))
        try:
            while True:
                event = await labels.events.get()
                if isinstance(event, BaseException):
                    raise event
                if event is None:
                    return
                if isinstance(event, str):
                    changed, holder = await labels.relabel(event)
                    if changed:
                        await self._send(event, holder)
                    continue
                for session_id, holder in event.items():
                    await self._send(session_id, await labels.label(session_id, holder))
        finally:
            # Done with the lease generator before ``aclosing`` closes it.
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader

    async def _send(self, session_id: str, holder: SessionLeaseHolder | None) -> None:
        await self._send_notification(
            "session/lease/updated",
            SessionLeaseUpdate(session_id=session_id, lease_holder=holder),
        )

    def _finished(self, task: asyncio.Task[None]) -> None:
        if self._task is task:
            self._task = None


class _Labels:
    """The labelled leases one subscriber was last sent. ``events`` takes the
    lease changes and the sessions a connection took or let go of, in order.
    """

    def __init__(self, holds: SessionHolds, asker: object) -> None:
        self._holds = holds
        self._asker = asker
        self._leases: dict[str, SessionLeaseHolder] = {}
        self._sent: dict[str, SessionLeaseHolder] = {}
        self.events: asyncio.Queue[str | Leases | BaseException | None] = (
            asyncio.Queue()
        )
        # Before the snapshot is labelled, so no change is missed.
        self.close = holds.on_hold_changed(self.events.put_nowait)

    async def read(self, leases: LeaseChanges) -> None:
        try:
            async for changes in leases:
                self.events.put_nowait(changes)
        except Exception as error:
            self.events.put_nowait(error)
        else:
            self.events.put_nowait(None)

    async def label(
        self, session_id: str, holder: SessionLeaseHolder | None
    ) -> SessionLeaseHolder | None:
        if holder is None:
            self._leases.pop(session_id, None)
            self._sent.pop(session_id, None)
            return None
        self._leases[session_id] = holder
        label = await self._holds.holder_label(session_id, asker=self._asker)
        labelled = holder.model_copy(
            update={
                "client": None
                if label is None
                else SessionHolderClient(
                    client_pid=label.client_pid,
                    executable=label.executable,
                    terminal=label.terminal,
                )
            }
        )
        self._sent[session_id] = labelled
        return labelled

    async def relabel(self, session_id: str) -> tuple[bool, SessionLeaseHolder | None]:
        """Whether a hold change changed the session's label, and its holder.
        A session with no lease yet waits for the poll to bring it.
        """
        holder = self._leases.get(session_id)
        if holder is None:
            return False, None
        before = self._sent.get(session_id)
        after = await self.label(session_id, holder)
        return after != before, after


def _settle(future: asyncio.Future[bool], written: bool) -> None:
    if not future.done():
        future.set_result(written)
