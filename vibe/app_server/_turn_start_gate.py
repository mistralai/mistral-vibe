"""Hold the new Turns of one Session back while it is forked or moved.

The app server starts every Turn of a Session: a client's, a scheduled loop's,
a goal's continuation, a message from another Session, a subagent's loop. Each
start passes through ``admit`` for the runtime call that opens the Turn. A fork
holds the gate from preparing its folder until the runtime copied the source,
and a move until it lands, so no Turn starts in between, nor in the folder a
move leaves. No runtime lock is involved, so this needs nothing from the
Session API.

Steering a running Turn starts nothing and is never held.

One Turn does not go through ``admit`` yet: the next queued prompt, which the
local runtime opens itself, under its own turn-start lock. It waits in
``wait_open``, from the settle callback the local runtime awaits before opening
any Turn. To close the gate, a fork or a move first passes the runtime's own
boundary (``runtime_boundary``), so a queued prompt already past ``wait_open``
is open before the fork or the move starts. The target runtime has no queue,
so this goes once the app server owns the prompt queue and starts queued
prompts through ``admit`` like any other Turn.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib

type RuntimeBoundary = Callable[[], contextlib.AbstractAsyncContextManager[None]]


class TurnStartGate:
    """One Session's gate: Turn starts take turns with forks and moves."""

    def __init__(self, runtime_boundary: RuntimeBoundary | None = None) -> None:
        self._lock = asyncio.Lock()
        # Starts and holds queued for the lock: it can be free while one is
        # still to wake up and take it.
        self._waiting = 0
        self._open = asyncio.Event()
        self._open.set()
        self._runtime_boundary = runtime_boundary

    @contextlib.asynccontextmanager
    async def admit(self) -> AsyncIterator[None]:
        """Open one Turn: wait out a fork or a move, then keep the next one off
        until the runtime has accepted the Turn.

        Hold it around the runtime call, not the preparation before it, so a
        start still preparing its prompt does not delay a fork. On the local
        runtime that call also runs the settle callback.
        """
        async with self._taken():
            yield

    @contextlib.asynccontextmanager
    async def admit_now(self) -> AsyncIterator[bool]:
        """``admit`` without waiting: yields whether it admitted, and admits
        nothing while a fork, a move or another start holds the gate.
        """
        if self._lock.locked() or self._waiting:
            yield False
            return
        # A free lock no one waits for is taken without suspending: nothing
        # can take it between the check and here.
        async with self._lock:
            yield True

    @contextlib.asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        """Keep every new Turn out while a fork or a move runs.

        Waits for a start already inside ``admit``, or a queued prompt the
        runtime is already opening, to reach the runtime first, so the caller
        then reads a state that includes its Turn.
        """
        async with self._taken():
            await self._close()
            try:
                yield
            finally:
                self._open.set()

    async def wait_open(self) -> None:
        """Wait out a fork or a move, for the queued prompt the local runtime
        opens on its own, which never takes ``admit``.
        """
        await self._open.wait()

    @contextlib.asynccontextmanager
    async def _taken(self) -> AsyncIterator[None]:
        self._waiting += 1
        try:
            await self._lock.acquire()
        finally:
            self._waiting -= 1
        try:
            yield
        finally:
            self._lock.release()

    async def _close(self) -> None:
        if self._runtime_boundary is None:
            self._open.clear()
            return
        # Only passed, not held: holding it would also block other callers of
        # the runtime's turn-start lock for the whole fork or move.
        async with self._runtime_boundary():
            self._open.clear()
