"""The goal side of a Unified Harness session adapter.

Owns the session's goal store and its life cycle: restore, suspension when the
session closes, the rewind hand-off, publishing each change to clients as a
``session/updated`` patch of ``PublicSession.goal``, and the per-turn work the
adapter reports: binding turns, accounting, and the notes the model receives.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
import time
from typing import Any, Protocol
from uuid import uuid4

from vibe.app_server._goal import GOAL_TOOL_NAMES, GoalChange, GoalController, GoalHost
from vibe.app_server._goal_cost import GoalSpend
from vibe.app_server._goal_engine import (
    GoalEffects,
    TurnEnd,
    TurnOrigin,
    TurnOutcome,
    bind_turn,
    budget_reached_note,
    end_turn,
    observe_usage,
    settle_abandoned_turns,
    user_action_note,
    with_running_turns,
)
from vibe.app_server._goal_notices import (
    MODEL_GOAL_SET_ID_PREFIX,
    GoalNotice,
    change_notice,
    continuation_notice,
    made_in_turn,
    with_block_cause,
    with_turn_failure,
)
from vibe.app_server._goal_store import (
    GOAL_FILENAME,
    GoalAccounting,
    GoalStoreError,
    UnifiedGoalStore,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_projection import (
    APPROVAL_CANCEL_TURN_REASON,
    USER_INTERRUPT_REASONS,
)
from vibe.app_server._time import now_ms
from vibe.app_server.models import (
    DiscardedGenerationOutcome,
    GoalStatus,
    GoalStatusReason,
    JsonPatchOperation,
    PublicEffectEntry,
    PublicGoal,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicSession,
    PublicSessionState,
    PublicTurn,
    PublicTurnStatus,
    TokenUsage,
)
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.observability.logging import logger

__all__ = [
    "APPROVAL_CANCEL_TURN_REASON",
    "GOAL_TOOL_ROUTES",
    "GoalSessionHooks",
    "GoalTurnClock",
    "UnifiedGoalHost",
    "UnifiedSessionGoal",
    "billable_token_count",
    "billable_tokens",
    "goal_path",
    "goal_turn_outcome",
    "suspended",
    "turn_tool_effects",
    "turn_wrote_text",
]


def goal_path(session_dir: Path) -> Path:
    return session_dir / GOAL_FILENAME


def suspended(goal: PublicGoal | None) -> PublicGoal | None:
    """An active goal as a closed session keeps it: paused, waiting for the user."""
    if goal is None or goal.status is not GoalStatus.ACTIVE:
        return goal
    return goal.model_copy(
        update={
            "status": GoalStatus.PAUSED,
            "status_reason": GoalStatusReason.SUSPENDED,
            "revision": goal.revision + 1,
            "updated_at": now_ms(),
        }
    )


class GoalSessionHooks(Protocol):
    """What the goal needs of its session adapter."""

    def publish_goal_patch(self, patch: tuple[JsonPatchOperation, ...]) -> None: ...

    def publish_notice(self, message: str) -> None: ...

    async def tell_model(self, note: str) -> None:
        """Give the model a hidden note in its context; only called while idle."""
        ...

    def steer_model(
        self, note: str, *, turn_id: str, on_missed: Callable[[], None] | None = None
    ) -> bool:
        """Send a hidden note into the running turn ``turn_id``, in the background.

        False when ``turn_id`` is not the running turn. ``on_missed`` runs when
        it could not be sent.
        """
        ...

    def record_goal_event(self, name: str, properties: dict[str, Any]) -> None:
        """Send a telemetry event; never raises."""
        ...

    async def record_goal_notice(self, notice: GoalNotice, turn_id: str | None) -> None:
        """Persist one goal notice in the session's public history."""
        ...

    def goal_notice_recorded(self, goal_id: str, event: str) -> bool:
        """Whether a notice of ``event`` for that goal is already recorded."""
        ...


class UnifiedGoalHost(GoalHost):
    """Presents a Unified session adapter as a ``GoalHost``."""

    def __init__(
        self,
        *,
        require_session: Callable[[str], None],
        available: Callable[[], bool],
        max_token_budget: Callable[[], int | None],
        cost_budget_available: Callable[[], bool],
        changed: Callable[[GoalChange], None],
    ) -> None:
        self._require_session = require_session
        self._available = available
        self._max_token_budget = max_token_budget
        self._cost_budget_available = cost_budget_available
        self._changed = changed

    def require_session(self, session_id: str) -> None:
        self._require_session(session_id)

    def goals_available(self) -> bool:
        return self._available()

    def max_token_budget(self) -> int | None:
        return self._max_token_budget()

    def cost_budget_available(self) -> bool:
        return self._cost_budget_available()

    def goal_changed(self, change: GoalChange) -> None:
        self._changed(change)


class UnifiedSessionGoal:
    """One root session's goal: store, controller, and life cycle."""

    def __init__(
        self,
        session_dir: Path,
        *,
        hooks: GoalSessionHooks,
        require_session: Callable[[str], None],
        available: Callable[[], bool],
        max_token_budget: Callable[[], int | None],
        cost_budget_available: Callable[[], bool],
        persistent: Callable[[], bool],
    ) -> None:
        self._hooks = hooks
        # User actions the model has not been told about yet.
        self._pending_notes: list[str] = []
        self._notes_lock = asyncio.Lock()
        # Transcript notices not recorded yet, in order.
        self._pending_notices: list[tuple[GoalNotice, str | None]] = []
        self._flush_lock = asyncio.Lock()
        # The goal as it was before a stop the model or engine made in a running
        # turn; its notice waits for the turn to end.
        self._stopped_from: PublicGoal | None = None
        # The goal right after that stop, for when it has left the store by the
        # time its turn ends: a goal created after it in the same turn.
        self._stopped_to: PublicGoal | None = None
        # The stopped goal's leftover milliseconds and charged spend at the stop.
        self._stopped_remainder_ms = 0
        self._stopped_spend = GoalSpend()
        # Where that stop's notice belongs in ``_pending_notices``. Notices from
        # here on were queued after the stop and wait so they cannot precede it.
        self._stop_at: int | None = None
        # Turns bound to the stopped goal. Their usage stays here when a later
        # goal drops the binding, so the notice can still charge the turn.
        self._stopped_turns: frozenset[str] = frozenset()
        # Latest usage reported for a turn, until it ends.
        self._turn_usage: dict[str, _TurnUsage] = {}
        # What a running turn had spent when a goal the model created replaced
        # the goal it stopped: the stopped goal keeps that, the new one is
        # charged only the rest of the turn.
        self._turn_offsets: dict[str, _TurnUsage] = {}
        # A goal the model created during a running turn, which that turn joins.
        self._model_created: str | None = None
        # The goal clients last received, to skip unchanged patches.
        self._published: PublicGoal | None = None
        self.store = UnifiedGoalStore(goal_path(session_dir), persistent=persistent)
        self.controller = GoalController(
            UnifiedGoalHost(
                require_session=require_session,
                available=available,
                max_token_budget=max_token_budget,
                cost_budget_available=cost_budget_available,
                changed=self._changed,
            ),
            self.store,
        )

    @property
    def goal(self) -> PublicGoal | None:
        return self.store.goal

    async def restore(self, *, running_turn_id: str | None = None) -> None:
        """Load the goal; an active one comes back paused, waiting for the user.

        ``running_turn_id`` is a turn the reopened session carries on, which
        stays bound so its end charges it.
        """
        try:
            await self.store.restore()
        except GoalStoreError as exc:
            try:
                quarantine_path = await self.store.quarantine_corrupt_store()
            except GoalStoreError as recovery_exc:
                raise SessionBackendError(
                    ProtocolErrorCode.INTERNAL_ERROR, f"{exc}. {recovery_exc}"
                ) from recovery_exc
            logger.warning("Quarantined a corrupt goal", exc_info=exc)
            self._hooks.publish_notice(
                "The saved goal could not be restored. It was disabled and "
                f"preserved at {quarantine_path}."
            )
            return
        if self.store.accounting.turns:
            try:
                await self.store.update(
                    lambda goal, accounting: settle_abandoned_turns(
                        goal, accounting, running_turn_id=running_turn_id
                    )
                )
            except GoalStoreError as exc:
                logger.warning(
                    "Failed to settle the goal's abandoned turns", exc_info=exc
                )
        await self._finish_completed_goal()
        await self.suspend()

    async def _finish_completed_goal(self) -> None:
        """Finish a goal the model completed in a turn the session never ended.

        The completion is reported and cleared when its turn ends; a session
        closed or killed during that turn leaves it ``complete`` on disk, so
        restore reports and clears it instead.
        """
        goal = self.store.goal
        if goal is None or goal.status is not GoalStatus.COMPLETE:
            return
        notice = change_notice(
            None, goal.model_copy(update={"status": GoalStatus.ACTIVE}), goal
        )
        # The notice may have landed before the clear did not: once is enough.
        if notice is not None and not self._hooks.goal_notice_recorded(
            goal.goal_id, "completed"
        ):
            self._pending_notices.append((notice, None))
            await self.flush_notices()
        await self._clear_complete_goal(goal.goal_id)

    async def suspend(self) -> None:
        """Pause an active goal so no automatic work starts without the user."""
        try:
            await self.store.flush()
        except GoalStoreError as exc:
            logger.warning("Failed to save the goal's running turns", exc_info=exc)
        if self.store.goal is None or self.store.goal.status is not GoalStatus.ACTIVE:
            return
        try:
            await self.store.update(
                lambda goal, accounting: (suspended(goal), accounting)
            )
        except GoalStoreError as exc:
            logger.warning("Failed to suspend the goal", exc_info=exc)

    async def adopt(self, goal: PublicGoal | None, accounting: GoalAccounting) -> None:
        """Take over the goal of the session this one replaces (a rewind)."""
        try:
            await self.store.replace(goal, accounting)
        except GoalStoreError as exc:
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR, str(exc)
            ) from exc

    async def release(self) -> tuple[PublicGoal | None, GoalAccounting]:
        """Hand the goal over to a replacing session; this one keeps none."""
        handed = (self.store.goal, self.store.accounting)
        try:
            await self.store.replace(None)
        except GoalStoreError as exc:
            logger.warning("Failed to release the goal", exc_info=exc)
        return handed

    def set_since(self, at_ms: int) -> bool:
        """Whether the goal was set at or after ``at_ms``.

        A rewind to a message older than the goal goes back to a conversation
        that never had it.
        """
        goal = self.store.goal
        return goal is not None and goal.created_at >= at_ms

    async def forget_set_since(self, at_ms: int) -> None:
        """Clear a goal set at or after ``at_ms``, for an in-place rewind before it.

        A goal set earlier stays, with its counters. The notes the model has
        not received yet are about that goal, so they go with it. The rewind
        has landed by then: a failure to clear only leaves the goal behind.
        """
        cleared = await self._clear_if(
            lambda goal: goal.created_at >= at_ms,
            source="rewind",
            failure="Failed to clear the goal a rewind went back past",
        )
        if not cleared:
            return
        self._pending_notes.clear()
        self._publish()

    async def persist_after_promotion(self, *, was_ephemeral: bool) -> None:
        if not was_ephemeral:
            return
        try:
            await self.store.persist()
        except GoalStoreError as exc:
            logger.warning(
                "Failed to persist the goal after session promotion", exc_info=exc
            )
            self._hooks.publish_notice(
                "The session was saved, but its goal could not be saved. It stays "
                "active until this session closes."
            )

    def _changed(self, change: GoalChange) -> None:
        self._publish()
        _record_change(self._hooks, change.source, change.previous, change.goal)
        # A stop waits for the end of its turn so its notice has the final
        # counts. Notices queued after it wait too, or a new goal would show
        # before the goal it replaced had finished.
        if change.source == "model" and change.action == "set" and change.goal:
            self._model_created = change.goal.goal_id
        if change.source == "user" or change.action == "set":
            notice = change_notice(change.action, change.previous, change.goal)
            if notice is not None:
                if change.source == "model":
                    notice = made_in_turn(notice, change.turn_id)
                if change.source == "model" and change.action == "set":
                    notice = replace(
                        notice, entry_id=f"{MODEL_GOAL_SET_ID_PREFIX}{uuid4()}"
                    )
                self._pending_notices.append((notice, None))
        else:
            self._note_stop(change.previous, change.goal)
        if change.source == "user":
            note = user_action_note(change.action, change.previous, change.goal)
            if note is None:
                return
            # A new objective reaches the turn working on the goal at once;
            # every other note waits for the next idle moment.
            if _objective_changed(change) and self._steer_objective(note, change):
                return
            self._pending_notes.append(note)

    def _steer_objective(self, note: str, change: GoalChange) -> bool:
        """Send a new objective into the running turn bound to the goal; whether
        it is on its way.

        Only a turn working on the active goal gets it, told to end so the
        next continuation takes the new objective: a loop or auto-fix turn, or
        a turn the goal does not own, reads ``note`` at the next idle moment,
        as does a turn the note misses.
        """
        goal = change.goal
        if goal is None or goal.status is not GoalStatus.ACTIVE:
            return False
        in_turn = user_action_note(change.action, change.previous, goal, in_turn=True)
        if in_turn is None:
            return False
        bound = [
            turn_id
            for turn_id, turn in self.store.accounting.turns.items()
            if turn.goal_id == goal.goal_id
        ]
        return any(
            self._hooks.steer_model(
                in_turn,
                turn_id=turn_id,
                on_missed=partial(self._note_if_current, note, goal),
            )
            for turn_id in bound
        )

    def _note_if_current(self, note: str, goal: PublicGoal | None) -> None:
        """Queue ``note`` for the next idle moment, unless its goal moved on."""
        current = self.store.goal
        if (
            goal is None
            or current is None
            or current.goal_id != goal.goal_id
            or current.objective_revision != goal.objective_revision
        ):
            return
        self._pending_notes.append(note)

    async def flush_notices(self) -> None:
        """Record the pending transcript notices, in order, once each.

        Notices queued after a deferred stop wait with it. Recording the stop
        first keeps a later "Goal set" from appearing before the completion.
        """
        # The turn end (event stream) and a continuation (loop task) flush at
        # the same time; each notice must be recorded once, by one of them.
        async with self._flush_lock:
            while self._pending_notices and (
                self._stop_at is None or self._stop_at > 0
            ):
                pending = self._pending_notices[0]
                notice, turn_id = pending
                try:
                    await self._hooks.record_goal_notice(notice, turn_id)
                except Exception:
                    # Kept, in order, for the next flush: a notice is only
                    # dropped once it is recorded.
                    logger.warning("Failed to record a goal notice", exc_info=True)
                    return
                # Recording yields, and a stop may have been queued ahead of
                # this notice meanwhile: drop this one, wherever it now is.
                index = next(
                    (
                        i
                        for i, queued in enumerate(self._pending_notices)
                        if queued is pending
                    ),
                    None,
                )
                if index is None:
                    continue
                del self._pending_notices[index]
                if self._stop_at is not None and index < self._stop_at:
                    self._stop_at -= 1

    async def continuation_started(self, turn_id: str, *, notice_id: str) -> None:
        """Bind the continuation turn and mark where it starts in the transcript.

        The notice is recorded as ``notice_id``, the id of the turn's hidden
        message: a rewind to the notice is a rewind to that message.
        """
        await self.turn_started(turn_id, TurnOrigin.CONTINUATION)
        goal = self.store.goal
        # Only a turn bound to the active goal works on it; one started just
        # after a stop does not.
        if (
            goal is not None
            and goal.status is GoalStatus.ACTIVE
            and self.bound(turn_id)
        ):
            number = self.store.accounting.continuations
            notice = replace(continuation_notice(goal, number), entry_id=notice_id)
            self._pending_notices.append((notice, turn_id))
        await self.flush_notices()

    async def flush_notes(self) -> None:
        """Deliver the notes about user actions, in order, once each.

        A note leaves the queue only once delivered: a failed delivery (say, a
        turn that started meanwhile) keeps it and the next idle moment retries.
        """
        # Two idle moments can flush at once; each note goes out once, by one.
        async with self._notes_lock:
            while self._pending_notes:
                note = self._pending_notes[0]
                try:
                    await self._hooks.tell_model(note)
                except Exception:
                    logger.warning("Failed to tell the model about a goal change")
                    return
                index = next(
                    (
                        i
                        for i, queued in enumerate(self._pending_notes)
                        if queued is note
                    ),
                    None,
                )
                if index is not None:
                    del self._pending_notes[index]

    async def track_turn(
        self, turn_id: str, origin: TurnOrigin, *, started: bool
    ) -> None:
        """Bind a starting turn; a running one binds only to a goal the model
        created in it, so that turn is charged too.
        """
        goal = self.store.goal
        if not started and (
            goal is None or goal.goal_id != self._model_created or self.bound(turn_id)
        ):
            return
        if not started:
            # Only the turn that created the goal joins it, and only once: a
            # later running turn must not bind to it on a resume.
            self._model_created = None
        if not started and turn_id in self._stopped_turns:
            self._turn_offsets[turn_id] = self._turn_usage.get(turn_id, _TurnUsage())
        await self.turn_started(turn_id, origin)

    async def turn_started(self, turn_id: str, origin: TurnOrigin) -> None:
        await self._apply(
            lambda goal, accounting: GoalEffects(
                goal, bind_turn(goal, accounting, turn_id=turn_id, origin=origin)
            )
        )

    async def turn_progressed(
        self, turn_id: str, *, tokens: int, time_ms: int, spend: GoalSpend | None = None
    ) -> None:
        """Record a turn's running counts; ``spend`` is what it spent by model."""
        # Kept even after a replacement drops the binding: the stop notice is
        # the only remaining record of what the completed goal spent.
        if turn_id in self._stopped_turns or turn_id in self.store.accounting.turns:
            self._turn_usage[turn_id] = self._turn_usage.get(
                turn_id, _TurnUsage()
            ).at_least(
                _TurnUsage(tokens, time_ms, GoalSpend() if spend is None else spend)
            )
        if turn_id not in self.store.accounting.turns:
            return
        offset = self._turn_offsets.get(turn_id, _TurnUsage())
        budget_stops: list[PublicGoal] = []

        def step(goal: PublicGoal | None, accounting: GoalAccounting) -> GoalEffects:
            effects = observe_usage(
                goal,
                accounting,
                turn_id=turn_id,
                turn_tokens=max(0, tokens - offset.tokens),
                turn_time_ms=max(0, time_ms - offset.time_ms),
                turn_spend=None if spend is None else spend.minus(offset.spend),
            )
            if (
                goal is not None
                and goal.status is GoalStatus.ACTIVE
                and effects.goal is not None
                and effects.goal.status is GoalStatus.BUDGET_LIMITED
            ):
                budget_stops.append(effects.goal)
            return effects

        # Running counts stay in memory; the file is written when the turn
        # ends or the goal changes.
        effects = await self._apply(step, accounting_only=True)
        # A stop the store failed to record leaves the goal active: no note.
        if (
            budget_stops
            and effects.goal is not None
            and effects.goal.status is GoalStatus.BUDGET_LIMITED
        ):
            # The turn goes on to its end: ask it to wrap up instead of
            # starting new work.
            self._hooks.steer_model(budget_reached_note(effects.goal), turn_id=turn_id)

    async def turn_ended(self, end: TurnEnd) -> None:
        # A goal the model created belongs to the turn that created it.
        self._model_created = None
        await self._apply(
            lambda goal, accounting: end_turn(goal, accounting, end, now_ms=now_ms())
        )
        await self._report_stop(end)
        await self.flush_notices()

    async def block(self, goal_id: str, cause: str) -> bool:
        """Block the active goal ``goal_id`` that cannot go on; whether it was.

        For a goal no turn can work on (its model needs a plan upgrade, its
        next turn would not start, its session is archived): left active, it
        would wait with nothing to tell the user it stopped. The reason is
        ``turn_failed``, the goal's next turn could not run, which a released
        app server reads too, and the notice says why, in ``cause``.
        """
        outcome: list[tuple[PublicGoal, PublicGoal]] = []

        def mutation(
            current: PublicGoal | None, accounting: GoalAccounting
        ) -> tuple[PublicGoal | None, GoalAccounting]:
            if (
                current is None
                or current.goal_id != goal_id
                or current.status is not GoalStatus.ACTIVE
            ):
                return current, accounting
            blocked = current.model_copy(
                update={
                    "status": GoalStatus.BLOCKED,
                    "status_reason": GoalStatusReason.TURN_FAILED,
                    "revision": current.revision + 1,
                    "updated_at": now_ms(),
                }
            )
            outcome.append((current, blocked))
            return blocked, accounting

        try:
            await self.store.update(mutation)
        except GoalStoreError as exc:
            logger.warning("Failed to block the goal", exc_info=exc)
            return False
        if not outcome:
            return False
        previous, blocked = outcome[0]
        _record_change(self._hooks, "engine", previous, blocked)
        self._publish()
        notice = change_notice(None, previous, blocked)
        if notice is not None:
            self._pending_notices.append((with_block_cause(notice, cause), None))
        await self.flush_notices()
        return True

    def _note_stop(self, previous: PublicGoal | None, goal: PublicGoal | None) -> None:
        """Remember a stop until its turn ends, and the turns then bound to it."""
        if self._stopped_from is not None or goal is None:
            return
        if change_notice(None, previous, goal) is None:
            return
        self._stopped_from = previous
        self._stopped_to = goal
        self._stop_at = len(self._pending_notices)
        # The stopped goal's own leftover milliseconds and charged spend: a
        # goal that replaces it resets the accounting, so they must be read now.
        self._stopped_remainder_ms = self.store.accounting.time_remainder_ms
        self._stopped_spend = self.store.accounting.spend
        bound = {
            turn_id: _TurnUsage(turn.tokens, turn.time_ms, turn.spend)
            for turn_id, turn in self.store.accounting.turns.items()
            if turn.goal_id == goal.goal_id
        }
        self._stopped_turns = frozenset(bound)
        for turn_id, counted in bound.items():
            self._turn_usage[turn_id] = self._turn_usage.get(
                turn_id, _TurnUsage()
            ).at_least(counted)

    async def _report_stop(self, end: TurnEnd) -> None:
        """Show the stop after its turn, with that turn charged; a complete
        goal is then done and leaves the session.
        """
        turn_id = end.turn_id
        previous, self._stopped_from = self._stopped_from, None
        stopped, self._stopped_to = self._stopped_to, None
        index = self._stop_at
        self._stop_at = None
        # A turn a new goal joined is split: the stopped goal keeps its share.
        offset = self._turn_offsets.pop(turn_id, None)
        spent = (
            (self._turn_usage.get(turn_id) if offset is None else offset)
            if turn_id in self._stopped_turns
            else None
        )
        for stopped_turn in self._stopped_turns:
            self._turn_usage.pop(stopped_turn, None)
        self._stopped_turns = frozenset()
        self._turn_usage.pop(turn_id, None)
        goal = self.store.goal
        reported = goal
        if stopped is not None and (goal is None or goal.goal_id != stopped.goal_id):
            # Replaced or cleared before the turn could be charged onto it.
            reported = _with_turn_usage(
                stopped,
                spent,
                carried_ms=self._stopped_remainder_ms,
                charged_spend=self._stopped_spend,
            )
        self._stopped_spend = GoalSpend()
        notice = change_notice(None, previous, reported)
        # Only a goal this failure blocked says why: a goal completed or
        # stopped at its budget before the turn failed keeps its own notice.
        if (
            notice is not None
            and end.outcome is TurnOutcome.FAILED
            and reported is not None
            and reported.status is GoalStatus.BLOCKED
            and reported.status_reason is GoalStatusReason.TURN_FAILED
        ):
            notice = with_turn_failure(
                notice, end.error_message, retryable=end.error_retryable
            )
        if notice is not None:
            at = len(self._pending_notices) if index is None else index
            self._pending_notices.insert(at, (notice, turn_id))
        if goal is None or goal.status is not GoalStatus.COMPLETE:
            return
        await self.flush_notices()
        if await self._clear_complete_goal(goal.goal_id):
            self._publish()

    async def _clear_complete_goal(self, complete_id: str) -> bool:
        """Clear a complete goal that is done; whether it was cleared.

        Only that goal, and only while still complete: recording its notice
        yields, so a goal set meanwhile must survive. The clear ends the goal's
        life, so it is reported like the user's ``/goal clear``.
        """
        return await self._clear_if(
            lambda goal: (
                goal.goal_id == complete_id and goal.status is GoalStatus.COMPLETE
            ),
            source="engine",
            failure="Failed to clear the complete goal",
        )

    async def _clear_if(
        self, clear: Callable[[PublicGoal], bool], *, source: str, failure: str
    ) -> bool:
        """Clear the goal if ``clear`` holds for it, under the store lock; whether
        it was cleared. The clear is reported as ``source`` made it.
        """
        cleared: list[PublicGoal] = []

        def mutation(
            current: PublicGoal | None, accounting: GoalAccounting
        ) -> tuple[PublicGoal | None, GoalAccounting]:
            if current is None or not clear(current):
                return current, accounting
            cleared.append(current)
            return None, GoalAccounting()

        try:
            await self.store.update(mutation)
        except GoalStoreError as exc:
            logger.warning(failure, exc_info=exc)
            return False
        if not cleared:
            return False
        _record_change(self._hooks, source, cleared[0], None)
        return True

    def bound(self, turn_id: str) -> bool:
        return turn_id in self.store.accounting.turns

    @property
    def stop_pending(self) -> bool:
        """Whether a stop waits for the end of its turn to be reported."""
        return self._stopped_from is not None

    async def _apply(
        self,
        step: Callable[[PublicGoal | None, GoalAccounting], GoalEffects],
        *,
        accounting_only: bool = False,
    ) -> GoalEffects:
        outcome: list[tuple[PublicGoal | None, GoalEffects]] = []

        def mutation(
            goal: PublicGoal | None, accounting: GoalAccounting
        ) -> tuple[PublicGoal | None, GoalAccounting]:
            # Read the goal under the store lock: a change committed while this
            # one waited must not be reported again.
            effects = step(goal, accounting)
            outcome.append((goal, effects))
            return effects.goal, effects.accounting

        try:
            await self.store.update(mutation, accounting_only=accounting_only)
        except GoalStoreError as exc:
            logger.warning("Failed to record goal accounting", exc_info=exc)
            return GoalEffects(self.store.goal, self.store.accounting)
        previous, effects = outcome[0]
        if effects.goal != previous:
            _record_change(self._hooks, "engine", previous, effects.goal)
            self._note_stop(previous, effects.goal)
        self._publish()
        return effects

    def _publish(self) -> None:
        live = self.live_goal
        if live == self._published:
            return
        self._published = live
        self._hooks.publish_goal_patch(goal_patch(live))

    @property
    def live_goal(self) -> PublicGoal | None:
        """The goal with its running turns counted, as clients see it.

        ``tokens_used`` and ``time_used_seconds`` are charged when a turn ends;
        until then this adds what the goal's running turns spent so far.
        """
        return with_running_turns(self.store.goal, self.store.accounting)


def _objective_changed(change: GoalChange) -> bool:
    return (
        change.action == "edit"
        and change.previous is not None
        and change.goal is not None
        and change.previous.objective != change.goal.objective
    )


def _record_change(
    hooks: GoalSessionHooks,
    source: str,
    previous: PublicGoal | None,
    goal: PublicGoal | None,
) -> None:
    """Telemetry for one change. Never the objective: only ids, states, counts."""
    if goal is not None and (previous is None or previous.goal_id != goal.goal_id):
        hooks.record_goal_event(
            "vibe.goal.created",
            {
                "goal_id": goal.goal_id,
                "source": source,
                "has_token_budget": goal.token_budget is not None,
                "objective_chars": len(goal.objective),
            },
        )
        return
    if previous is None:
        return
    if goal is None:
        hooks.record_goal_event(
            "vibe.goal.deleted",
            {
                "goal_id": previous.goal_id,
                "source": source,
                "status": previous.status.value,
                **_counts(previous),
            },
        )
        return
    if goal.status is previous.status:
        _record_edit(hooks, source, previous, goal)
        return
    hooks.record_goal_event(
        "vibe.goal.updated",
        {
            "goal_id": goal.goal_id,
            "source": source,
            "previous_status": previous.status.value,
            "status": goal.status.value,
            "status_reason": (
                goal.status_reason.value if goal.status_reason is not None else None
            ),
            **_counts(goal),
        },
    )


def _record_edit(
    hooks: GoalSessionHooks, source: str, previous: PublicGoal, goal: PublicGoal
) -> None:
    """Telemetry for an edit that keeps the status: what changed, not to what."""
    has_objective_changed = goal.objective != previous.objective
    has_token_budget_changed = goal.token_budget != previous.token_budget
    if not (has_objective_changed or has_token_budget_changed):
        return
    hooks.record_goal_event(
        "vibe.goal.updated",
        {
            "goal_id": goal.goal_id,
            "source": source,
            "previous_status": previous.status.value,
            "status": goal.status.value,
            "has_objective_changed": has_objective_changed,
            "has_token_budget_changed": has_token_budget_changed,
            "objective_chars": len(goal.objective),
            **_counts(goal),
        },
    )


@dataclass(frozen=True, slots=True)
class _TurnUsage:
    tokens: int = 0
    time_ms: int = 0
    spend: GoalSpend = field(default_factory=GoalSpend)

    def at_least(self, other: _TurnUsage) -> _TurnUsage:
        return _TurnUsage(
            max(self.tokens, other.tokens),
            max(self.time_ms, other.time_ms),
            self.spend.at_least(other.spend),
        )


def _with_turn_usage(
    goal: PublicGoal,
    spent: _TurnUsage | None,
    *,
    carried_ms: int,
    charged_spend: GoalSpend,
) -> PublicGoal:
    """The goal plus one turn's usage, the same charge ``end_turn`` applies."""
    if spent is None:
        return goal
    return goal.model_copy(
        update={
            "tokens_used": goal.tokens_used + spent.tokens,
            "time_used_seconds": goal.time_used_seconds
            + (carried_ms + spent.time_ms) // 1000,
            "cost": charged_spend.plus(spent.spend).cost(
                cost_budgeted=goal.cost_budget_usd is not None
            ),
        }
    )


def _counts(goal: PublicGoal) -> dict[str, Any]:
    return {
        "tokens_used": goal.tokens_used,
        "time_used_seconds": goal.time_used_seconds,
        "has_token_budget": goal.token_budget is not None,
    }


def goal_patch(goal: PublicGoal | None) -> tuple[JsonPatchOperation, ...]:
    # ``goal`` is omitted while unset, so ``add`` sets or replaces it and
    # ``remove`` drops it.
    if goal is None:
        return (JsonPatchOperation(op="remove", path="/goal"),)
    return (
        JsonPatchOperation(
            op="add", path="/goal", value=goal.model_dump(mode="json", by_alias=True)
        ),
    )


GOAL_TOOL_ROUTES = frozenset(f"vibe.{name}" for name in GOAL_TOOL_NAMES)


@dataclass(slots=True)
class _ClockedTurn:
    start_tokens: int
    started_at: float
    # Time spent waiting for the user (an approval, a question), not charged.
    waited: float = 0.0
    waiting_since: float | None = None
    start_spend: GoalSpend = field(default_factory=GoalSpend)


class GoalTurnClock:
    """Running token, spend and time counts of the turns a goal may charge.

    Tokens and spend are the session's totals (root and subagents) minus what
    they were when the turn started. Time excludes every wait for the user.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.turns: dict[str, _ClockedTurn] = {}

    def start(
        self,
        turn_id: str,
        tokens: int,
        *,
        spend: GoalSpend | None = None,
        elapsed_s: float = 0.0,
    ) -> None:
        """Clock ``turn_id`` from ``tokens`` and ``spend``, as if it began
        ``elapsed_s`` ago.
        """
        self.turns[turn_id] = _ClockedTurn(
            start_tokens=tokens,
            started_at=self._clock() - elapsed_s,
            start_spend=GoalSpend() if spend is None else spend,
        )

    def spent(self, turn_id: str, spend: GoalSpend) -> GoalSpend:
        """What ``turn_id`` spent, given the session's total ``spend`` now."""
        turn = self.turns.get(turn_id)
        if turn is None:
            return GoalSpend()
        return spend.minus(turn.start_spend)

    def observe_callbacks(self, waiting: bool) -> None:
        now = self._clock()
        for turn in self.turns.values():
            if waiting and turn.waiting_since is None:
                turn.waiting_since = now
            elif not waiting and turn.waiting_since is not None:
                turn.waited += now - turn.waiting_since
                turn.waiting_since = None

    def progress(self, turn_id: str, tokens: int) -> tuple[int, int]:
        turn = self.turns.get(turn_id)
        if turn is None:
            return 0, 0
        now = self._clock()
        waited = turn.waited + (
            now - turn.waiting_since if turn.waiting_since is not None else 0.0
        )
        elapsed = max(0.0, now - turn.started_at - waited)
        return max(0, tokens - turn.start_tokens), int(elapsed * 1000)

    def ended(self, turn_id: str, tokens: int, *, duration_ms: int) -> tuple[int, int]:
        """What ``turn_id`` spent, given that it ran for ``duration_ms``.

        For a turn whose end was seen late: the clock has run on since it
        ended, so its time is the turn's own duration, less the waits the
        clock saw, never more than the clock counted.
        """
        used, clocked_ms = self.progress(turn_id, tokens)
        turn = self.turns.get(turn_id)
        waited_ms = int(turn.waited * 1000) if turn is not None else 0
        return used, max(0, min(clocked_ms, duration_ms - waited_ms))

    def add_baseline(self, tokens: int, *, spend: GoalSpend | None = None) -> None:
        if tokens > 0 or spend is not None:
            for turn in self.turns.values():
                turn.start_tokens += max(0, tokens)
                if spend is not None:
                    turn.start_spend = turn.start_spend.plus(spend)

    def forget(self, turn_id: str) -> None:
        self.turns.pop(turn_id, None)


def billable_tokens(root: PublicSessionState, children: Iterable[PublicSession]) -> int:
    """Prompt minus cached plus completion tokens, root and subagents together."""
    return billable_token_count(root.session.token_usage) + sum(
        billable_token_count(child.token_usage) for child in children
    )


def billable_token_count(usage: TokenUsage | None) -> int:
    if usage is None:
        return 0
    return max(0, usage.input_tokens - usage.cached_input_tokens) + usage.output_tokens


def turn_tool_effects(
    history: Iterable[PublicHistoryEntry], turn_id: str
) -> list[tuple[str, str]]:
    """``(tool_name, status)`` of the turn's settled tool calls."""
    return [
        (entry.detail.tool_name, entry.state.status)
        for entry in history
        if isinstance(entry, PublicEffectEntry)
        and entry.turn_id == turn_id
        and entry.state.status in {"completed", "failed", "cancelled", "skipped"}
    ]


def turn_wrote_text(history: Iterable[PublicHistoryEntry], turn_id: str) -> bool:
    """Whether the model wrote answer text in the turn, whitespace aside.

    A discarded generation never entered the model's context: it does not count.
    """
    return any(
        isinstance(entry, PublicMessageEntry)
        and entry.role == "assistant"
        and entry.turn_id == turn_id
        and not isinstance(entry.outcome, DiscardedGenerationOutcome)
        and entry.text.strip()
        for entry in history
    )


def goal_turn_outcome(turn: PublicTurn, interrupt_reason: str | None) -> TurnOutcome:
    """How ``turn`` ended, given why it was interrupted, if it was."""
    match turn.status:
        case PublicTurnStatus.FAILED:
            return TurnOutcome.FAILED
        case PublicTurnStatus.INTERRUPTED:
            if interrupt_reason in USER_INTERRUPT_REASONS:
                return TurnOutcome.INTERRUPTED_BY_USER
            return TurnOutcome.INTERRUPTED
        case _:
            return TurnOutcome.COMPLETED
