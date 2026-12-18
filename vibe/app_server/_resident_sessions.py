"""A cap on the sessions this process keeps open for clients that can reopen them.

Every channel whose client declares ``capabilities.idleSessionRelease`` registers
its open session here. While more than ``max_resident_sessions`` are resident, the
least recently used ones that are idle and not shown are released the way the idle
timer releases them (``session/released``): the client closes the channel and
reopens the session when it is used again. Sessions released but not yet closed do
not count. The count, not the process size, is the trigger: how much of a closed
session's memory the allocator returns varies, the number held does not.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Protocol

logger = logging.getLogger(__name__)

RESIDENT_MIN_IDLE_S = 60.0
RESIDENT_RECHECK_S = 30.0


class ResidentSession(Protocol):
    @property
    def last_used(self) -> float: ...

    @property
    def shown(self) -> bool: ...

    @property
    def released(self) -> bool:
        """Told to release for the cap and not used since: it no longer counts."""
        ...

    async def release_if_idle(self) -> bool:
        """Release the session if nothing uses it; True means ``released`` is now set."""
        ...

    def used_within_minimum_idle(self) -> bool: ...

    def resident_cap(self) -> Callable[[], Awaitable[int]] | None:
        """Reads the cap as this session's channel does; None when it cannot.

        Every session's channel reads the same user config.
        """
        ...


class ResidentSessions:
    def __init__(self) -> None:
        self._sessions: set[ResidentSession] = set()
        self._task: asyncio.Task[None] | None = None

    def add(self, session: ResidentSession) -> None:
        self._sessions.add(session)

    def discard(self, session: ResidentSession) -> None:
        self._sessions.discard(session)

    def enforce(self) -> None:
        """Release what is over the cap, now and while it stays over."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._enforce())

    def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()

    def _resident(self) -> list[ResidentSession]:
        """The counting sessions, the most recently used first."""
        return sorted(
            (s for s in self._sessions if not s.released),
            key=lambda s: s.last_used,
            reverse=True,
        )

    async def _enforce(self) -> None:
        while True:
            # The check can outlive every channel that started it, so it reads
            # the cap through a session that is still resident.
            read_cap = next(
                (
                    cap
                    for session in self._resident()
                    if (cap := session.resident_cap())
                ),
                None,
            )
            if read_cap is None:
                return
            try:
                cap = await read_cap()
            except Exception:
                logger.warning("Could not read the resident session cap", exc_info=True)
                # The next session opened or used starts the check again.
                return
            resident = self._resident()
            excess = len(resident) - cap
            if cap <= 0 or excess <= 0:
                return
            released_any = False
            for session in reversed(resident):
                if excess <= 0 or session.used_within_minimum_idle():
                    break
                if session.shown:
                    continue
                try:
                    released = await session.release_if_idle()
                except Exception:
                    logger.warning(
                        "Could not release a resident session", exc_info=True
                    )
                    continue
                if released:
                    released_any = True
                    excess -= 1
            if not released_any:
                await asyncio.sleep(RESIDENT_RECHECK_S)
