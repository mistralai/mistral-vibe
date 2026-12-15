from __future__ import annotations

import asyncio
import gc

from vibe.app_server._target_preload import (
    expects_target_sessions,
    preload_target_runtime,
)
from vibe.observability.logging import logger

# With the default young threshold, objects that only live through one streamed
# batch or one store load reach the old generation, and with ~24 active
# sessions full collections of the multi-GB heap then ran every ~12 s, each
# stopping every thread for 1-1.7 s.
_YOUNG_THRESHOLD = 50_000


async def tune_gc_for_serving(*, target_sessions_possible: bool) -> None:
    """For the app server's own process, once its serving modules are loaded:
    they live as long as the process, so no collection needs to walk them.
    The target runtime's modules join them when ``target_sessions_possible``
    and this process expects target Sessions (``_target_preload``); they
    would load after the freeze otherwise. No collection first: it would cost
    startup ~30 ms for the little garbage imports leave, which the freeze
    keeps, and would not move the next collection either, since the freeze
    already restarts the young generation's count.

    Call it before serving: the freeze keeps everything alive, so a Session
    open by then would never have its reference cycles collected.
    """
    _, middle, old = gc.get_threshold()
    # Before the target runtime loads: at the default threshold its import
    # runs ~380 young collections, ~100 ms.
    gc.set_threshold(_YOUNG_THRESHOLD, middle, old)
    if target_sessions_possible:
        await _preload_target_runtime_if_expected()
    gc.freeze()


async def _preload_target_runtime_if_expected() -> None:
    # It reads files: off the event loop.
    if not await asyncio.to_thread(_guess_target_sessions):
        return
    try:
        # On the event loop, which serves nothing yet.
        preload_target_runtime()
    # Serving goes on: a target Session loads the runtime itself, and fails
    # there as it would have.
    except Exception:
        logger.warning(
            "Could not load the target runtime before serving", exc_info=True
        )


def _guess_target_sessions() -> bool:
    # Errors stay in the worker thread: on some Python 3.12 releases (3.12.3
    # among them), a StopIteration raised into the awaiting future leaves the
    # await waiting forever.
    try:
        return expects_target_sessions()
    except Exception:
        logger.warning(
            "Could not guess whether this process runs target Sessions", exc_info=True
        )
        return False
