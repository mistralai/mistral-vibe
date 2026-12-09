from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import logging
from typing import Final, Literal

from vibe.app_server._time import now_ms as _default_now_ms

logger = logging.getLogger(__name__)

SMART_APPROVE_DEFAULT_TIMEOUT_SECONDS = 300
CONSECUTIVE_TIMEOUT_LIMIT = 3
TIMEOUT_REASON_PREFIX: Final = "Tool approval timed out"
_SECONDS_PER_MINUTE = 60

type TimeoutCallback = Callable[[str, str, str, bool], Awaitable[bool]]


def resolve_approval_timeout(
    configured_seconds: int | None, *, smart_approve: bool
) -> float | None:
    if configured_seconds == 0:
        return None
    if configured_seconds is not None:
        return float(configured_seconds)
    return float(SMART_APPROVE_DEFAULT_TIMEOUT_SECONDS) if smart_approve else None


def format_timeout_duration(seconds: float) -> str:
    whole = max(1, int(round(seconds)))
    if whole >= _SECONDS_PER_MINUTE and whole % _SECONDS_PER_MINUTE == 0:
        return f"{whole // _SECONDS_PER_MINUTE}m"
    return f"{whole}s"


def approval_timeout_reason(
    timeout_seconds: float, *, fast_failed: bool = False
) -> str:
    if fast_failed:
        return (
            f"{TIMEOUT_REASON_PREFIX} immediately: the previous "
            f"{CONSECUTIVE_TIMEOUT_LIMIT} approval prompts went unanswered, "
            "so this call was denied without waiting. Treat it as denied and "
            "try a different approach or continue with other work; do not "
            "immediately retry the exact same call."
        )
    duration = format_timeout_duration(timeout_seconds)
    return (
        f"{TIMEOUT_REASON_PREFIX} after {duration}: the user did not respond "
        "in time, so this call did not run. Treat it as denied and try a "
        "different approach or continue with other work; do not immediately "
        "retry the exact same call."
    )


def remaining_timeout_seconds(
    timeout_seconds: float, opened_at_ms: int | None, *, now_ms_value: int
) -> float:
    if opened_at_ms is None:
        return timeout_seconds
    elapsed = max(0.0, (now_ms_value - opened_at_ms) / 1000.0)
    return max(0.0, timeout_seconds - elapsed)


class ApprovalTimeoutState:
    """Shared timeout policy and consecutive-timeout counter for one root Session."""

    def __init__(
        self,
        timeout_seconds: Callable[[], float | None],
        *,
        now_ms: Callable[[], int] = _default_now_ms,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._now_ms = now_ms
        self._consecutive_timeouts = 0
        self._activity_generation = 0
        self._changed = asyncio.Event()

    @property
    def consecutive_timeouts(self) -> int:
        return self._consecutive_timeouts

    @property
    def activity_generation(self) -> int:
        return self._activity_generation

    def current_timeout(self) -> float | None:
        return self._timeout_seconds()

    def now_ms(self) -> int:
        return self._now_ms()

    def fast_failing(self) -> bool:
        return (
            self.current_timeout() is not None
            and self._consecutive_timeouts >= CONSECUTIVE_TIMEOUT_LIMIT
        )

    def remaining_for(
        self, opened_at_ms: int | None
    ) -> tuple[float, float, bool] | None:
        timeout = self.current_timeout()
        if timeout is None:
            return None
        if self._consecutive_timeouts >= CONSECUTIVE_TIMEOUT_LIMIT:
            return 0.0, timeout, True
        remaining = remaining_timeout_seconds(
            timeout, opened_at_ms, now_ms_value=self._now_ms()
        )
        return remaining, timeout, False

    def record_timeout(self) -> None:
        self._consecutive_timeouts += 1

    def undo_timeout(self, generation: int) -> None:
        if self._activity_generation == generation and self._consecutive_timeouts > 0:
            self._consecutive_timeouts -= 1

    def record_user_activity(self) -> None:
        self._consecutive_timeouts = 0
        self._activity_generation += 1

    def notify_changed(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def wait_for_answer[T](
        self, awaitable: Awaitable[T], *, opened_at_ms: int | None
    ) -> tuple[Literal["answered"], T] | tuple[Literal["timed_out"], str, bool]:
        answer_task: asyncio.Task[T] = asyncio.ensure_future(awaitable)
        try:
            while True:
                plan = self.remaining_for(opened_at_ms)
                changed = self._changed
                delay = None if plan is None else plan[0]
                if plan is not None and plan[0] <= 0.0:
                    if answer_task.done():
                        return ("answered", answer_task.result())
                    return (
                        "timed_out",
                        approval_timeout_reason(plan[1], fast_failed=plan[2]),
                        plan[2],
                    )
                outcome = await _wait_answer_or_change(answer_task, changed, delay)
                if outcome == "answered":
                    return ("answered", answer_task.result())
                if outcome == "changed":
                    continue
                assert plan is not None
                return (
                    "timed_out",
                    approval_timeout_reason(plan[1], fast_failed=plan[2]),
                    plan[2],
                )
        finally:
            if not answer_task.done():
                answer_task.cancel()
                with suppress(asyncio.CancelledError):
                    await answer_task


async def _wait_answer_or_change[T](
    answer_task: asyncio.Task[T], changed: asyncio.Event, timeout: float | None
) -> Literal["answered", "changed", "timed_out"]:
    change_task = asyncio.create_task(changed.wait())
    try:
        done, _ = await asyncio.wait(
            {answer_task, change_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        if not change_task.done():
            change_task.cancel()
            with suppress(asyncio.CancelledError):
                await change_task
    if answer_task.done():
        return "answered"
    if change_task in done:
        return "changed"
    return "timed_out"


_RETRY_DELAY_SECONDS: Final = 5.0


@dataclass(slots=True)
class _WatchedApproval:
    opened_at_ms: int | None
    task: asyncio.Task[None] | None = None
    in_flight: bool = False


class ApprovalTimeoutScheduler:
    """Schedules per-callback expiry tasks for local-runtime approvals."""

    def __init__(
        self,
        state: ApprovalTimeoutState,
        on_timeout: TimeoutCallback,
        *,
        retry_delay_s: float = _RETRY_DELAY_SECONDS,
    ) -> None:
        self._state = state
        self._on_timeout = on_timeout
        self._retry_delay_s = retry_delay_s
        self._watched: dict[tuple[str, str], _WatchedApproval] = {}
        self._closed = False

    def watch(
        self, session_id: str, callback_id: str, *, opened_at_ms: int | None = None
    ) -> None:
        if self._closed:
            return
        key = (session_id, callback_id)
        if key in self._watched:
            return
        self._watched[key] = _WatchedApproval(opened_at_ms=opened_at_ms)
        self._arm(key)

    def cancel(self, session_id: str, callback_id: str) -> None:
        entry = self._watched.pop((session_id, callback_id), None)
        if (
            entry is not None
            and entry.task is not None
            and not entry.task.done()
            and not entry.in_flight
        ):
            entry.task.cancel()

    def on_user_activity(self) -> None:
        self._state.record_user_activity()

    def reconcile(self) -> None:
        self._state.notify_changed()
        if self._closed:
            return
        for key in tuple(self._watched):
            self._arm(key)

    async def close(self) -> None:
        self._closed = True
        entries = list(self._watched.values())
        self._watched.clear()
        tasks = [
            entry.task
            for entry in entries
            if entry.task is not None and not entry.task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _arm(self, key: tuple[str, str], *, min_delay_s: float = 0.0) -> None:
        entry = self._watched.get(key)
        if entry is None or entry.in_flight:
            return
        if (
            entry.task is not None
            and not entry.task.done()
            and entry.task is not asyncio.current_task()
        ):
            entry.task.cancel()
        entry.task = None
        plan = self._state.remaining_for(entry.opened_at_ms)
        if plan is None:
            return
        delay, timeout, fast_failed = plan
        entry.task = asyncio.create_task(
            self._run(key, max(delay, min_delay_s), timeout, fast_failed),
            name=f"vibe-approval-timeout-{key[1]}",
        )

    async def _run(
        self, key: tuple[str, str], delay: float, timeout: float, fast_failed: bool
    ) -> None:
        entry: _WatchedApproval | None = None
        try:
            if delay > 0.0:
                await asyncio.sleep(delay)
            entry = self._watched.get(key)
            if self._closed or entry is None:
                return
            current_timeout = self._state.current_timeout()
            if current_timeout is None:
                return
            reason = approval_timeout_reason(timeout, fast_failed=fast_failed)
            entry.in_flight = True
            # Count before awaiting the runtime so a follow-up prompt opened
            # while the deny round-trip settles already sees the new streak.
            generation = self._state.activity_generation
            self._state.record_timeout()
            try:
                settled = await self._on_timeout(key[0], key[1], reason, fast_failed)
            except BaseException:
                entry.in_flight = False
                self._state.undo_timeout(generation)
                raise
            entry.in_flight = False
            self._watched.pop(key, None)
            if not settled:
                self._state.undo_timeout(generation)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Approval timeout handler failed for %s", key[1], exc_info=True
            )
            if (
                not self._closed
                and entry is not None
                and self._watched.get(key) is entry
            ):
                self._arm(key, min_delay_s=self._retry_delay_s)


__all__ = [
    "CONSECUTIVE_TIMEOUT_LIMIT",
    "SMART_APPROVE_DEFAULT_TIMEOUT_SECONDS",
    "TIMEOUT_REASON_PREFIX",
    "ApprovalTimeoutScheduler",
    "ApprovalTimeoutState",
    "approval_timeout_reason",
    "format_timeout_duration",
    "remaining_timeout_seconds",
    "resolve_approval_timeout",
]
