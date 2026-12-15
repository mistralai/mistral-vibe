"""Holding a session's start for a background fetch, within a cap.

A wait ends when its fetch's task ends or when its cap expires, counted from
when the wait is created. A ``BackgroundFetch`` creates its one wait with its
task, so every wait on it ends at the fetch's own deadline. Neither keeps
memory of past fetches. After a failure, a session that opens within the
``RemoteCache`` retry delay finds its fetch already over and does not wait;
one that opens later waits for the retry. A fetch still running at one
session's cap is waited for again by the next session, within its own cap.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from vibe.core.utils.concurrency import cancel_pending
from vibe.observability.logging import logger


class FetchWait:
    """A session waiting on a fetch: done once the fetch's task (or any future
    standing for it) ends or the cap expires. The cap counts from creation;
    create it in the running loop.
    """

    def __init__(
        self, task: asyncio.Future[Any], *, name: str, cap_seconds: float
    ) -> None:
        self._task = task
        self._name = name
        self._cap_seconds = cap_seconds
        self._done = asyncio.Event()
        self._logged = False
        self._cap = asyncio.get_running_loop().call_later(cap_seconds, self._expire)
        task.add_done_callback(self._settle)

    @property
    def done(self) -> bool:
        return self._done.is_set()

    async def until_fetched(self) -> None:
        """Until the fetch itself ends, however long: the cap bounds ``wait``,
        not this.
        """
        await asyncio.wait({self._task})

    async def wait(self) -> None:
        await self._done.wait()
        # Logged only when the cap cut a wait short: a fetch nothing waits for
        # may run past it unnoticed.
        if not self._task.done() and not self._logged:
            self._logged = True
            logger.info(
                "%s not ready within %ss; continuing without it",
                self._name,
                self._cap_seconds,
            )

    def _settle(self, _task: asyncio.Future[Any]) -> None:
        self._cap.cancel()
        self._done.set()

    def _expire(self) -> None:
        if not self._task.done():
            self._done.set()


class BackgroundFetch:
    """A fetch a session runs in the background, with one deadline.

    Every wait on it ends once the fetch ends or ``cap_seconds`` after it
    started, whichever comes first, so a session that waits for the same fetch
    from several places (its start, its first turn, a model pick) never waits
    past the fetch's own cap. ``holds_start`` says whether the session's start
    and first turn wait for it; any other waiter decides for itself.
    """

    def __init__(
        self,
        fetch: Coroutine[Any, Any, None],
        *,
        name: str,
        cap_seconds: float,
        holds_start: bool,
    ) -> None:
        self.holds_start = holds_start
        self.task = asyncio.create_task(fetch)
        # Created with the task: its cap is the fetch's one deadline.
        self._wait = FetchWait(self.task, name=name, cap_seconds=cap_seconds)

    @property
    def waiting(self) -> bool:
        """Whether a wait on the fetch would still hold: running, within its cap."""
        return not self._wait.done

    async def wait(self) -> None:
        await self._wait.wait()

    def cancel(self) -> asyncio.Task[None] | None:
        """Cancel the fetch if it still runs, and return it to await."""
        return cancel_pending(self.task)
