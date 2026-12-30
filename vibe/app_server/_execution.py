from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Collection, Iterable, Sequence
import contextlib
from pathlib import Path
from types import FrameType
from typing import Any

from vibe.observability.logging import logger

SHUTDOWN_TIMEOUT_SECONDS = 5.0
_MAX_AWAIT_DEPTH = 64
_MAX_SHOWN_FRAMES = 6


def raise_if_cancelled(errors: Sequence[BaseException]) -> None:
    """Re-raise the first cancellation among collected errors, logging the rest."""
    cancelled: asyncio.CancelledError | None = None
    dropped: list[BaseException] = []
    for exc in errors:
        found = _find_cancellation(exc) if cancelled is None else None
        if found is None:
            dropped.append(exc)
            continue
        cancelled = found
        if isinstance(exc, BaseExceptionGroup):
            _, rest = exc.split(asyncio.CancelledError)
            if rest is not None:
                dropped.append(rest)
    if cancelled is None:
        return
    for exc in dropped:
        logger.warning("Shutdown error dropped for a cancellation", exc_info=exc)
    raise cancelled


def _find_cancellation(exc: BaseException) -> asyncio.CancelledError | None:
    if isinstance(exc, asyncio.CancelledError):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            if (found := _find_cancellation(inner)) is not None:
                return found
    return None


async def cancel_tasks[ResultT](
    tasks: Iterable[asyncio.Task[ResultT]],
    *,
    label: str,
    timeout: float = SHUTDOWN_TIMEOUT_SECONDS,
) -> list[BaseException]:
    pending = set(tasks)
    for task in pending:
        task.cancel()
    if not pending:
        return []
    done, pending = await asyncio.wait(pending, timeout=timeout)
    errors: list[BaseException] = []
    for task in done:
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except BaseExceptionGroup as group:
            # Shutdowns that collect their errors wrap the cancellation sent here.
            _, rest = group.split(asyncio.CancelledError)
            if rest is not None:
                errors.append(rest)
        except BaseException as exc:
            errors.append(exc)
    if pending:
        errors.append(TaskCancelTimeoutError(label, pending))
    return errors


class TaskCancelTimeoutError(TimeoutError):
    """Tasks still running after ``cancel_tasks`` waited for their cancellation."""

    def __init__(self, label: str, pending: Collection[asyncio.Task[Any]]) -> None:
        self.pending_tasks = tuple(sorted(_describe_task(task) for task in pending))
        super().__init__(
            f"Timed out cancelling {len(pending)} {label} task(s): "
            + "; ".join(self.pending_tasks)
        )


def _describe_task(task: asyncio.Task[Any]) -> str:
    """The task's name and its chain of awaits, innermost last."""
    frames: list[str] = []
    awaited: object = task.get_coro()
    for _ in range(_MAX_AWAIT_DEPTH):
        frame = _suspended_frame(awaited)
        if frame is None:
            break
        code = frame.f_code
        frames.append(
            f"{code.co_qualname} ({Path(code.co_filename).name}:{frame.f_lineno})"
        )
        awaited = _awaited_by(awaited)
    shown = " > ".join(frames[-_MAX_SHOWN_FRAMES:]) or "no frame"
    return f"{task.get_name()} at {shown}"


def _suspended_frame(awaitable: object) -> FrameType | None:
    for attribute in ("cr_frame", "gi_frame", "ag_frame"):
        if isinstance(frame := getattr(awaitable, attribute, None), FrameType):
            return frame
    return None


def _awaited_by(awaitable: object) -> object:
    for attribute in ("cr_await", "gi_yieldfrom", "ag_await"):
        if (awaited := getattr(awaitable, attribute, None)) is not None:
            return awaited
    return None


async def run_to_the_end(
    work: Awaitable[None], *, reraise_cancelled: bool = True
) -> None:
    """Await ``work`` to its end, even through repeated cancellations.

    A cancellation is re-raised once ``work`` ends, unless ``reraise_cancelled``
    is false; an error of ``work`` it then hides is logged.
    """
    task = asyncio.ensure_future(work)
    try:
        await asyncio.shield(task)
        return
    except asyncio.CancelledError:
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("Work a cancelled caller waited for failed", exc_info=error)
        if reraise_cancelled:
            raise
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task


_PROPAGATED_BASE_EXCEPTIONS = (asyncio.CancelledError, KeyboardInterrupt, SystemExit)


def _unwrap_single(group: BaseExceptionGroup[BaseException]) -> BaseException:
    current: BaseException = group
    while isinstance(current, BaseExceptionGroup) and len(current.exceptions) == 1:
        current = current.exceptions[0]
    return current


async def log_failure(work: Awaitable[object], what: str) -> None:
    """Await ``work``; log its failure as ``what`` instead of raising it.

    Catches ``Exception`` and ``BaseExceptionGroup`` (from shutdown paths), so
    cleanup failures never mask the caller's original error while
    ``asyncio.CancelledError``, ``KeyboardInterrupt``, and ``SystemExit`` still
    propagate.
    """
    try:
        await work
    except Exception:
        logger.warning("Could not %s", what, exc_info=True)
    except BaseExceptionGroup as exc:
        fatal, rest = exc.split(_PROPAGATED_BASE_EXCEPTIONS)
        if rest is not None:
            logger.warning("Could not %s", what, exc_info=rest)
        if fatal is not None:
            raise _unwrap_single(fatal)
