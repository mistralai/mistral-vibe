"""Finish work that must not be abandoned halfway when its caller is cancelled."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine


async def finish_despite_cancellation[T](
    work: Coroutine[object, object, T], *, name: str
) -> T:
    """Run ``work`` to its end even when the caller is cancelled meanwhile, however often.

    The caller's first cancellation is raised once ``work`` has finished; a
    failure of ``work`` is then noted on it. Only use it for work that cannot
    wait indefinitely, such as local storage I/O: the caller cannot stop
    waiting for it.
    """
    task = asyncio.create_task(work, name=name)
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            # Only the work's own cancellation is its outcome; any other is the
            # caller's, even one that arrives just as the work finishes.
            if cancellation is None and not task.cancelled():
                cancellation = error
        except BaseException:
            break
    if cancellation is None:
        return task.result()
    if not task.cancelled() and (failure := task.exception()) is not None:
        cancellation.add_note(f"The work also failed: {failure!r}")
    raise cancellation
