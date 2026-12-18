"""Release unused sessions so clients can close their channel, save the session,
and free its memory and lease:

- A session opened only to show it (``session/resume`` with ``viewing``) is
  released after ``VIEWED_SESSION_RELEASE_GRACE_S`` with ``reason="not_viewed"``.
- Any attached session of a client declaring ``capabilities.idleSessionRelease``
  is released after ``IDLE_SESSION_RELEASE_GRACE_S`` with ``reason="idle"``.
- Either is released after ``ARCHIVED_SESSION_RELEASE_GRACE_S`` once archived,
  by the user, another session or itself: a quick restore keeps it.
- Beyond ``max_resident_sessions`` of them in the process, the least recently
  used idle ones are released at once, with ``reason="idle"`` (``_resident_sessions``).

The client closes the channel rather than the server so requests sent before
reading ``session/released`` are answered first.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Literal

from vibe.app_server import _resident_sessions
from vibe.app_server._scheduled_loop_registry import keeps_open_for_loops
from vibe.app_server._session_backend_port import (
    SessionBackend,
    SessionBackendActiveWork,
    SessionBackendEphemeral,
    SessionBackendLoopScheduling,
    SessionBackendSubscriptionWork,
    SessionBackendTreeTurnWork,
    SessionBackendTurnEndActions,
    SessionBackendTurnWork,
)
from vibe.app_server.models import GoalStatus, PublicSessionState, PublicTurnStatus

logger = logging.getLogger(__name__)

type ReleaseReason = Literal["not_viewed", "idle"]

VIEWED_SESSION_RELEASE_GRACE_S = 300.0
IDLE_SESSION_RELEASE_GRACE_S = 900.0
ARCHIVED_SESSION_RELEASE_GRACE_S = 5.0
BUSY_RECHECK_S = 30.0

PROCESS_SUBSCRIBE_REQUESTS = frozenset({"config/subscribe", "session/stored/subscribe"})

REQUESTS_A_VIEW_SENDS = PROCESS_SUBSCRIBE_REQUESTS | frozenset({
    "agents/list",
    "artifacts/list",
    "artifacts/markViewed",
    "artifacts/subscribe",
    "artifacts/sync",
    "config/read",
    "events/read",
    "goal/get",
    "loops/list",
    "plugin/reload",
    "runtime/read",
    "session/backgroundProcess/output",
    "session/history/get",
    "session/history/list",
    "session/log/read",
    "session/markAsSeen",
    "session/markAsUnseen",
    "session/pendingCallbacks/read",
    "session/read",
    "session/sideQuestion",
    "session/states/subscribe",
    "session/suggestPrompt",
    "session/turn/queue/read",
    "session/turns/list",
    "session/view",
    "skills/list",
    "subscriptions/list",
})


def has_backend_work(
    root: SessionBackend, *, loop_handoff_available: bool = False
) -> bool:
    if isinstance(root, SessionBackendEphemeral) and root.ephemeral:
        return True
    if isinstance(root, SessionBackendTreeTurnWork):
        if root.has_tree_turn_work:
            return True
    elif isinstance(root, SessionBackendTurnWork) and root.has_turn_work:
        return True
    if isinstance(root, SessionBackendActiveWork) and root.has_tree_active_work:
        return True
    if (
        # A session woken for auto-fix is idle until its evaluation starts the
        # turn.
        isinstance(root, SessionBackendSubscriptionWork) and root.has_subscription_work
    ) or (
        isinstance(root, SessionBackendTurnEndActions)
        and root.keeps_open_for_turn_end_actions()
    ):
        return True
    return keeps_open_for_loops(root, loop_handoff_available=loop_handoff_available)


def is_unused(
    root: SessionBackend,
    state: PublicSessionState,
    *,
    loop_handoff_available: bool = False,
) -> bool:
    if has_backend_work(root, loop_handoff_available=loop_handoff_available):
        return False
    latest = state.latest_turn
    goal = state.session.goal
    loops_pin = bool(state.session.loops) and not (
        loop_handoff_available and isinstance(root, SessionBackendLoopScheduling)
    )
    return not (
        (latest is not None and latest.status is PublicTurnStatus.IN_PROGRESS)
        or state.is_quiescent is False
        or state.retrying is not None
        or state.active_callbacks
        or state.turn_queue.items
        or state.turn_queue.editing is not None
        or loops_pin
        or (goal is not None and goal.status is GoalStatus.ACTIVE)
        or state.session.owes_reply
        or any(process.status == "running" for process in state.background_processes)
    )


class IdleSessionRelease:
    def __init__(
        self,
        *,
        idle: Callable[[], Awaitable[bool]],
        release: Callable[[ReleaseReason], Awaitable[None]],
        received: Callable[[], object],
        residents: _resident_sessions.ResidentSessions | None = None,
        resident_cap: Callable[[], Awaitable[int]] | None = None,
    ) -> None:
        self._idle = idle
        self._release = release
        self._received = received
        self._residents = residents
        self._resident_cap = resident_cap
        self.last_used = 0.0
        self.released = False
        self._open = False
        self._view_only = False
        self._idle_enabled = False
        self._viewing = False
        self._archived = False
        self._timer: asyncio.Task[None] | None = None

    @property
    def shown(self) -> bool:
        return self._viewing

    def opened(self, *, viewing: bool, idle_enabled: bool) -> None:
        self._open = True
        self._view_only = viewing
        self._idle_enabled = idle_enabled
        self._viewing = viewing
        self._rearm()
        self._enforce_cap()

    def reopened(self, *, idle_enabled: bool) -> None:
        self._open = True
        self._view_only = False
        self._idle_enabled = idle_enabled
        self._rearm()
        self._enforce_cap()

    def viewing(self, viewing: bool) -> None:
        self._viewing = viewing
        self._rearm()

    def archived(self, archived: bool) -> None:
        if archived == self._archived:
            return
        self._archived = archived
        self._rearm()

    def requested(self, method: str) -> None:
        if not self._open:
            return
        if self._view_only:
            if method in REQUESTS_A_VIEW_SENDS:
                return
            logger.info("A session opened to show it is now in use: %s", method)
            self._view_only = False
            self._rearm()
            return
        if (
            self._idle_enabled
            and method != "session/view"
            and method not in PROCESS_SUBSCRIBE_REQUESTS
        ):
            self._rearm()

    def activity(self) -> None:
        if (
            self._open
            and not self._view_only
            and self._idle_enabled
            and not self._viewing
        ):
            self._rearm()

    def stop(self) -> None:
        if self._residents is not None:
            self._residents.discard(self)
        self._open = False
        self._view_only = False
        self._idle_enabled = False
        self._viewing = False
        self._archived = False
        self._cancel()

    def _rearm(self) -> None:
        self._touch()
        self._arm()

    def _arm(self) -> None:
        self._cancel()
        if not self._open or self._viewing:
            return
        if self._view_only:
            self._timer = asyncio.create_task(
                self._release_once_unused(
                    reason="not_viewed",
                    grace_s=self._grace(VIEWED_SESSION_RELEASE_GRACE_S),
                )
            )
        elif self._idle_enabled:
            self._timer = asyncio.create_task(
                self._release_once_unused(
                    reason="idle", grace_s=self._grace(IDLE_SESSION_RELEASE_GRACE_S)
                )
            )

    def _touch(self) -> None:
        kept = self.released
        self.released = False
        self.last_used = asyncio.get_running_loop().time()
        residents = self._residents
        if residents is None:
            return
        if self._open and self._idle_enabled:
            residents.add(self)
            if kept:
                self._enforce_cap()
        else:
            residents.discard(self)

    def used_within_minimum_idle(self) -> bool:
        return (
            asyncio.get_running_loop().time() - self.last_used
            < _resident_sessions.RESIDENT_MIN_IDLE_S
        )

    def resident_cap(self) -> Callable[[], Awaitable[int]] | None:
        return self._resident_cap

    def _enforce_cap(self) -> None:
        if self._residents is not None and self._open and self._idle_enabled:
            self._residents.enforce()

    async def release_if_idle(self) -> bool:
        if not self._open or not self._idle_enabled or self._viewing or self.released:
            return False
        if self._view_only or not await self._check_idle():
            return False
        if self._viewing or not self._open or self.released:
            return False
        if self.used_within_minimum_idle():
            return False
        self._cancel()
        self.released = True
        logger.info("Releasing an idle session over the resident cap")
        try:
            await self._release("idle")
        except Exception:
            logger.warning("Could not release an idle session", exc_info=True)
            self.released = False
            self._arm()
            return False
        # A client that kept it for a crossing request gets the idle check again.
        self._arm()
        return True

    def _grace(self, grace_s: float) -> float:
        return ARCHIVED_SESSION_RELEASE_GRACE_S if self._archived else grace_s

    def _cancel(self) -> None:
        timer = self._timer
        self._timer = None
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    async def _check_idle(self) -> bool:
        # A request received during the check may not have run yet.
        seen = self._received()
        try:
            return await self._idle() and self._received() == seen
        except Exception:
            logger.warning("Could not tell whether a session is idle", exc_info=True)
            return False

    async def _release_once_unused(
        self, *, reason: ReleaseReason, grace_s: float
    ) -> None:
        if reason == "not_viewed":
            await asyncio.sleep(grace_s)
            while not await self._check_idle():
                await asyncio.sleep(BUSY_RECHECK_S)
        else:
            loop = asyncio.get_running_loop()
            armed_at = loop.time()
            # Probe at BUSY_RECHECK_S so non-turn work finishing before the
            # first grace still gets a full quiescence window afterwards.
            await asyncio.sleep(min(grace_s, BUSY_RECHECK_S))
            was_busy = False
            while True:
                if await self._check_idle():
                    if was_busy:
                        was_busy = False
                        armed_at = loop.time()
                        await asyncio.sleep(grace_s)
                        continue
                    remaining = grace_s - (loop.time() - armed_at)
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                        continue
                    break
                was_busy = True
                await asyncio.sleep(BUSY_RECHECK_S)
        if self._timer is not asyncio.current_task():
            return
        self._timer = None
        logger.info("Releasing an idle session: %s", reason)
        self.released = True
        try:
            await self._release(reason)
        except Exception:
            logger.warning("Could not release an idle session", exc_info=True)
            self.released = False
        # A client that kept it for a crossing request gets another check after
        # a further grace with no viewer.
        if self._timer is None:
            self._arm()
