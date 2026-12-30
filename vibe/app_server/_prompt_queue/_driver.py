"""The app server's prompt queue for one open root Session.

It serves the ten queue routes, starts the next queued prompt itself when a
Turn completes, pauses after a failed or interrupted Turn, steers the head
prompt into a Turn that only waits, and keeps the queue saved between runs.
It hears Turn ends and history entries from the Session follower, and starts
Turns through ``QueueRuntime``, so it works on any runtime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator
import contextlib
import hashlib
import json
import logging
import time
from typing import Any, Final, Literal

from vibe.app_server._prompt_queue import _errors
from vibe.app_server._prompt_queue._ports import (
    QueueDocumentIO,
    QueueDocumentUnreadable,
    QueueHost,
    QueueRuntime,
    TurnStartRefused,
    TurnStartSource,
)
from vibe.app_server._prompt_queue._state import (
    InFlight,
    QueueCheckpoint,
    QueuedItem,
    QueueState,
    UnsettledSteer,
    settle_in_flight,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_follower import EndedTurn, SessionFollowerConsumer
from vibe.app_server.models import (
    PublicEffectEntry,
    PublicHistoryEntry,
    PublicTurnStatus,
    TurnInputEntry,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import ProtocolErrorCode

logger = logging.getLogger(__name__)

WAIT_TOOL_NAMES: Final = frozenset({"self.wait"})
"""The model's ``wait`` tool, as Vibe's history names it on both runtimes."""

_RUNNING_TOOL_STATUSES: Final = frozenset({"pending", "running", "blocked"})
_RETRY_SECONDS: Final = 0.5
_RETRY_MAX_SECONDS: Final = 30.0
_CLOSE_WAIT_SECONDS: Final = 5.0
# Refusals in a row, a compaction or a move ending meanwhile, before the queue
# pauses for the user: about two minutes of backoff.
_MAX_REFUSALS: Final = 8
# Failed ``was_taken`` checks in a row before an unsettled promotion goes back
# to the front paused so the user can act instead of leaving the queue stuck.
_MAX_SETTLE_CHECKS: Final = 8
_REMEMBERED_TURNS: Final = 256
# How long a lost steer's check may hold the queue lock.
_STEER_CHECK_SECONDS: Final = 10.0
# Errors a Turn start raises before anything runs: another Turn, a locked model.
_REFUSED_BEFORE_RUNNING: Final = frozenset({
    ProtocolErrorCode.CONFLICT,
    ProtocolErrorCode.FORBIDDEN,
})
# Errors a steer raises when the runtime refused it: nothing was applied.
_STEER_REFUSED: Final = _REFUSED_BEFORE_RUNNING | {
    ProtocolErrorCode.STALE_TURN,
    ProtocolErrorCode.INVALID_PARAMS,
}

type _Promotion = Literal["started", "context", "stopped", "retry", "refused"]


class PromptQueue(SessionFollowerConsumer):  # noqa: PLR0904 - one method per queue route and Session signal
    """One root Session's queued prompts, owned by the app server."""

    def __init__(
        self,
        session_id: str,
        *,
        runtime: QueueRuntime,
        host: QueueHost,
        document: QueueDocumentIO,
        state: QueueState | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self.session_id = session_id
        self._runtime = runtime
        self._host = host
        self._document = document
        self._state = state or QueueState()
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        # Serializes every change with its write, so the saved queue follows
        # the order changes were accepted in.
        self._lock = asyncio.Lock()
        self._drain_task: asyncio.Task[None] | None = None
        self._drain_requested = False
        # Queued Turn started by this queue whose ``turn_ended`` has not been
        # delivered by the follower yet. While set, ``_drain_head`` waits for
        # ``turn_ended`` even if the runtime already cleared ``active_turn_id``
        # on a fast failure, preventing concurrent ``schedule_drain`` calls
        # from promoting the next item ahead of the pause.
        self._awaiting_turn_end: str | None = None
        self._wait_steer_task: asyncio.Task[None] | None = None
        self._side_tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        # Turn ends already acted on, with their status: each is acted on once.
        self._handled_turn_ends: dict[str, PublicTurnStatus] = {}
        # Which queued prompt started each Turn, by the prompt's user entry
        # (known before the Turn's ID) and by Turn.
        self._item_by_entry: dict[str, str] = {}
        self._item_by_turn: dict[str, str] = {}
        # The current Turn's tool calls still running, by entry ID.
        self._running_tools: dict[str, str] = {}
        # Turns started ahead of the paused queue, and whether the user
        # resumed the queue while each ran.
        self._ahead_turns: dict[str, bool] = {}
        # Client resumes so far: a Turn admitted ahead learns of one sent
        # before its start returned.
        self._resumes = 0
        # Starts admitted ahead whose Turn is not known yet: like the Turns in
        # ``_ahead_turns``, they hold the queue, even once resumed.
        self._ahead_starts = 0
        # Steer retirements whose history entry still needs flushing before any
        # subsequent queue publish can omit the retired item.
        self._steer_flush_needed = 0
        self._steer_flush_done = 0

    # -- lifecycle -----------------------------------------------------------

    async def restore(self) -> None:
        """Load the saved queue, settle what a stopped process left in flight,
        and restore it paused. Call once, before the follower starts.
        """
        try:
            snapshot = await self._run_document(self._document.load)
        except QueueDocumentUnreadable as exc:
            raise _errors.unreadable(self.session_id, str(exc)) from exc
        if snapshot is None or snapshot.empty:
            return
        taken: dict[str, bool] = {}
        for in_flight in (snapshot.promotion, snapshot.steer):
            if in_flight is not None:
                taken[in_flight.key] = await self._was_taken(in_flight.item)
        settled = settle_in_flight(snapshot, lambda flight: taken[flight.key])
        self._state = QueueState.restore(settled, max_items=self._state.max_items)
        if taken:
            logger.info(
                "Settled queued prompts a stopped process left in flight",
                extra={
                    "session_id": self.session_id,
                    "retired": sum(taken.values()),
                    "requeued": len(taken) - sum(taken.values()),
                },
            )
            await self._save_quietly()

    async def close(self) -> None:
        self._closed = True
        tasks = [
            task
            for task in (self._drain_task, self._wait_steer_task, *self._side_tasks)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        if not tasks:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=_CLOSE_WAIT_SECONDS,
            )

    # -- reads ---------------------------------------------------------------

    @property
    def state(self) -> QueueState:
        return self._state

    @property
    def holds_turn_work(self) -> bool:
        """Work that keeps the Session open with no client: an item in flight,
        a queued Turn whose end has not been delivered yet, a drain under way,
        or an item that runs next. A paused queue waits for the user, and an
        edited head for its editor.
        """
        if self._state.in_flight or self._awaiting_turn_end is not None:
            return True
        if self._drain_task is not None and not self._drain_task.done():
            return True
        return self._state.peek_next() is not None

    def queue_item_for(self, turn_id: str, input_entry_id: str | None) -> str | None:
        """The queued prompt that started ``turn_id``, if one did."""
        item_id = self._item_by_turn.get(turn_id)
        if item_id is not None or input_entry_id is None:
            return item_id
        item_id = self._item_by_entry.get(input_entry_id)
        if item_id is not None:
            self._item_by_turn[turn_id] = item_id
            _trim(self._item_by_turn)
        return item_id

    def check_turn_start(
        self, source: TurnStartSource, *, injected: bool = False
    ) -> int | None:
        """Refuse a Turn start the queued prompts must go before. For one that
        runs ahead of a paused queue, a client's injected Turn such as
        ``/retry`` of the Turn that paused it, the admission to pass to
        ``starting_ahead``; otherwise ``None``.
        """
        if source == "queue" or not self._state.holds_items:
            return None
        if (
            source == "client"
            and injected
            and self._state.paused
            and self._state.promotion is None
        ):
            return self._resumes
        raise _errors.prompts_pending()

    def _started_ahead(self, turn_id: str, admission: int) -> None:
        """``turn_id`` runs ahead of the paused queue, which resumes once it
        completes. A resume sent since its admission counts as sent during it.
        """
        resumed = self._resumes > admission
        ended = self._handled_turn_ends.get(turn_id)
        if ended is None:
            self._ahead_turns[turn_id] = resumed
            _trim(self._ahead_turns)
            return
        # The follower can report the Turn's end before its start returns.
        holds = ended is PublicTurnStatus.INTERRUPTED or (
            ended is PublicTurnStatus.FAILED and not resumed
        )
        if not holds and self._state.resume():
            self._spawn(self._publish_then_drain())

    @contextlib.contextmanager
    def starting_ahead(self, admission: int) -> Iterator[AheadStart]:
        """Hold the queue while a start admitted ahead of it runs. Once it
        returns or fails, a queue resumed meanwhile may start its next prompt.
        """
        self._ahead_starts += 1
        try:
            yield AheadStart(
                lambda turn_id: self._started_ahead(turn_id, admission),
                self._ahead_abandoned,
            )
        finally:
            self._ahead_starts -= 1
            self.schedule_drain()

    def _ahead_abandoned(self, turn_id: str) -> None:
        """The Turn admitted ahead will never run: it stops holding the queue."""
        if self._ahead_turns.pop(turn_id, None) is not None:
            self.schedule_drain()

    # -- the queue routes ------------------------------------------------------

    async def enqueue(
        self,
        entries: list[TurnInputEntry],
        *,
        idempotency_key: str | None,
        request: object,
    ) -> tuple[str, bool, bool]:
        """Queue a prompt. Returns its ID, whether it waits behind work, and
        whether the queue changed: a retried request changes nothing. Call
        ``after_change`` once the response is sent when it did. A prompt
        queued during a compaction waits for its end.
        """
        item_id = self._state.new_item_id()
        async with self._lock:
            # Read under the lock: a promotion in flight has left the items
            # before its Turn exists, and a promoted Turn whose end has not
            # arrived yet still blocks draining until turn_ended settles it.
            waits = (
                self._runtime.active_turn_id() is not None
                or self._runtime.compacting()
                or self._runtime.running_shell()
                or self._awaiting_turn_end is not None
                or self._state.holds_items
            )
            checkpoint = self._state.checkpoint()
            added = self._state.enqueue(
                tuple(_with_entry_ids(entries, item_id)),
                idempotency_key=idempotency_key,
                params_digest=_digest(request),
                created_at=self._clock_ms(),
                item_id=item_id,
            )
            if added.duplicate:
                return added.item.id, waits, False
            await self._save_or_rollback(checkpoint, on_cancelled=self.after_change)
        return added.item.id, waits, True

    async def replace(
        self,
        queue_item_id: str,
        entries: list[TurnInputEntry],
        *,
        idempotency_key: str | None,
        request: object,
    ) -> tuple[str, bool]:
        """Replace a queued prompt. Returns its ID and whether the queue changed."""
        async with self._lock:
            checkpoint = self._state.checkpoint()
            added = self._state.replace(
                queue_item_id,
                tuple(_with_entry_ids(entries, queue_item_id)),
                idempotency_key=idempotency_key,
                params_digest=_digest(request),
            )
            if added.duplicate:
                return added.item.id, False
            await self._save_or_rollback(checkpoint, on_cancelled=self.after_change)
        return added.item.id, True

    async def start_edit(self, queue_item_id: str, edit_id: str) -> str:
        async with self._lock:
            edit = self._state.start_edit(queue_item_id, edit_id)
        await self._publish()
        return edit.queue_item_id

    async def save_edit(
        self,
        queue_item_id: str,
        edit_id: str,
        entries: list[TurnInputEntry],
        *,
        idempotency_key: str,
        request: object,
    ) -> tuple[str, bool]:
        """Save an edit. Returns the item's ID and whether the queue changed.

        Clients are told before the response, as the local runtime did: an
        editor that loses the response reads the saved item. Call
        ``drain_after_change`` once the response is sent when it changed.
        """
        digest = _digest(request)
        replayed = self._replayed_edit_save(idempotency_key, edit_id, digest)
        if replayed is not None:
            return replayed, False
        async with self._lock:
            # Again under the lock: a retry overlapping the first call finds
            # the receipt it just stored.
            replayed = self._replayed_edit_save(idempotency_key, edit_id, digest)
            if replayed is not None:
                return replayed, False
            checkpoint = self._state.checkpoint()
            added = self._state.save_edit(
                queue_item_id,
                edit_id,
                tuple(_with_entry_ids(entries, queue_item_id)),
                idempotency_key=idempotency_key,
                params_digest=digest,
            )
            await self._save_or_rollback(checkpoint, on_cancelled=self.after_change)
        await self._publish()
        return added.item.id, True

    def _replayed_edit_save(
        self, idempotency_key: str, edit_id: str, digest: str
    ) -> str | None:
        receipt = self._state.edit_save_receipt(idempotency_key)
        if receipt is None:
            return None
        if receipt.edit_id != edit_id or receipt.params_digest != digest:
            raise _errors.idempotency_conflict(idempotency_key)
        return receipt.queue_item_id

    async def cancel_edit(self, queue_item_id: str, edit_id: str) -> bool:
        """End an edit unchanged. Clients are told before the response, as on
        ``save_edit``; call ``drain_after_change`` once it is sent.
        """
        async with self._lock:
            cancelled = self._state.cancel_edit(queue_item_id, edit_id)
        if cancelled:
            await self._publish()
        return cancelled

    async def abandon_edit(self, queue_item_id: str, edit_id: str) -> None:
        async with self._lock:
            abandoned = self._state.abandon_edit(queue_item_id, edit_id)
        if abandoned:
            await self._publish()

    async def abandon_active_edit(self) -> None:
        async with self._lock:
            abandoned = self._state.abandon_active_edit()
        if abandoned:
            await self._publish()

    async def remove(self, queue_item_id: str) -> bool:
        async with self._lock:
            checkpoint = self._state.checkpoint()
            if not self._state.remove(queue_item_id):
                return False
            await self._save_or_rollback(checkpoint, on_cancelled=self.after_change)
        return True

    async def resume(self) -> bool:
        async with self._lock:
            resumed = self._state.resume()
        if resumed:
            self._resumes += 1
            for turn_id in self._ahead_turns:
                self._ahead_turns[turn_id] = True
        return resumed

    def after_change(self) -> None:
        """Once a change's response is sent: tell clients, then start the next
        prompt if it can start. A prompt never starts before its enqueue's
        response, which names its queue item.
        """
        self._spawn(self._publish_then_drain())

    def drain_after_change(self) -> None:
        """Once the response of a change clients were already told of is sent:
        start the next prompt if it can start.
        """
        self.schedule_drain()
        self._schedule_wait_steer()

    def _replayed_steer(self, queue_item_id: str, expected_turn_id: str) -> str | None:
        receipt = self._state.steer_receipt(queue_item_id)
        if receipt is None:
            return None
        if receipt.turn_id != expected_turn_id:
            raise _errors.steer_receipt_conflict(f"queue-steer:{queue_item_id}")
        return receipt.turn_id

    async def steer(self, queue_item_id: str, expected_turn_id: str) -> str:
        """Steer a queued prompt into the running Turn. Returns that Turn."""
        replayed = self._replayed_steer(queue_item_id, expected_turn_id)
        if replayed is not None:
            return replayed
        self._reject_compaction()
        active = self._runtime.active_turn_id()
        if active != expected_turn_id:
            raise _errors.stale_turn(active)
        async with self._lock:
            # Again under the lock: a retry overlapping the first call finds
            # the receipt it just stored.
            replayed = self._replayed_steer(queue_item_id, expected_turn_id)
            if replayed is not None:
                return replayed
            item = self._state.require_steerable(queue_item_id)
            in_flight = self._state.begin_steer(item, expected_turn_id=expected_turn_id)
            try:
                await self._save()
            except Exception as exc:
                self._state.abort_steer(queue_item_id)
                raise _errors.storage_failed(self.session_id, str(exc)) from exc
            # Once submitted, the outcome settles even if the caller goes away:
            # a steer the runtime accepted is never put back in the queue.
            try:
                _, cancelled = await _uncancellable(
                    self._runtime.steer_queued_turn(
                        item, expected_turn_id=expected_turn_id, key=in_flight.key
                    )
                )
            except Exception as exc:
                if isinstance(exc, SessionBackendError) and exc.code in _STEER_REFUSED:
                    landed, cancelled = await self._settle_refused_steer(
                        item, expected_turn_id=expected_turn_id
                    )
                    error = (
                        exc
                        if landed is None
                        else _errors.already_steered(queue_item_id, landed)
                    )
                    if landed is not None and not self._closed:
                        self._spawn(self._publish())
                    if cancelled is not None:
                        raise cancelled from error
                    if error is exc:
                        raise
                    raise error from exc
                # The reply may be lost after the runtime applied the steer.
                taken, cancelled = await self._settle_failed_steer(
                    item, expected_turn_id=expected_turn_id
                )
                if not taken:
                    if cancelled is not None:
                        raise cancelled from exc
                    raise
            self._host.queued_steer_landed()
            cancelled = await self._finish_steer_locked(
                item, turn_id=expected_turn_id, cancelled=cancelled
            )
            await self._save_quietly()
        if cancelled is not None:
            if not self._closed:
                self._spawn(self._publish())
            raise cancelled
        await self._publish()
        return expected_turn_id

    # -- follower consumer ---------------------------------------------------

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        if not isinstance(entry, PublicEffectEntry):
            return
        if entry.state.status in _RUNNING_TOOL_STATUSES:
            self._running_tools[entry.id] = entry.detail.tool_name or entry.title
        else:
            self._running_tools.pop(entry.id, None)
        self._schedule_wait_steer()

    def turn_ended(self, ended: EndedTurn) -> None:
        self._running_tools.clear()
        if self._awaiting_turn_end == ended.turn_id:
            self._awaiting_turn_end = None
        if ended.turn_id in self._handled_turn_ends:
            return
        # No final Turn: a newer Turn replaced it in the same update, which
        # only a queued prompt does after a completed Turn.
        status = (
            ended.turn.status if ended.turn is not None else PublicTurnStatus.COMPLETED
        )
        self._handled_turn_ends[ended.turn_id] = status
        _trim(self._handled_turn_ends)
        released = self._ahead_turns.pop(ended.turn_id, None)
        if status is PublicTurnStatus.COMPLETED:
            if released is not None and self._state.resume():
                self._spawn(self._publish_then_drain())
                return
            self.schedule_drain()
            return
        # A resume while the Turn ran outlives its failure; an interrupt is
        # the user's latest stop and holds the queue again.
        if status is PublicTurnStatus.FAILED and released:
            self.schedule_drain()
            return
        self.pause_for_user()

    def pause_for_user(self) -> None:
        """Hold the queue for the user: after a failed or interrupted Turn, or
        an interrupted `!` command, which ends without a Turn end.
        """
        # At once, not in a task: a drain scheduled earlier must find it paused.
        if self._state.pause():
            self._spawn(self._publish())

    def history_reset(self) -> None:
        # A rewind can leave an older, long-ended Turn as the latest: that is
        # no Turn end to act on. The running tool calls are read again.
        self._running_tools.clear()
        self._awaiting_turn_end = None
        # Nor may a Turn admitted ahead that no longer runs get its end
        # reported: it stops holding the queue, which loses only its resume on
        # completion. A reset can also come mid-Turn, when the stream recovers.
        active = self._runtime.active_turn_id()
        stale = [turn_id for turn_id in self._ahead_turns if turn_id != active]
        for turn_id in stale:
            del self._ahead_turns[turn_id]
        if stale:
            self.schedule_drain()
        self._spawn(self.read_running_tools())

    async def read_running_tools(self) -> None:
        """Read the running Turn's tool calls, when following starts or resets."""
        if self._runtime.active_turn_id() is None:
            return
        self.seed_running_tools(await self._host.running_turn_entries())

    def seed_running_tools(self, entries: list[PublicHistoryEntry]) -> None:
        """The running Turn's tool calls, read when following starts or resets."""
        self._running_tools = {
            entry.id: entry.detail.tool_name or entry.title
            for entry in entries
            if isinstance(entry, PublicEffectEntry)
            and entry.state.status in _RUNNING_TOOL_STATUSES
        }
        self._schedule_wait_steer()

    # -- drain -----------------------------------------------------------------

    def schedule_drain(self) -> None:
        """Start the next queued prompt if it can start now. Call it when what
        held the queue back ends without a Turn end, such as a compaction.
        """
        if self._closed:
            return
        task = self._drain_task
        if task is not None and not task.done():
            self._drain_requested = True
            return
        self._drain_requested = False
        self._drain_task = asyncio.ensure_future(self._drain())
        self._drain_task.add_done_callback(_log_failure)

    async def _drain(self) -> None:
        delay = _RETRY_SECONDS
        refusals = 0
        settle_checks = 0
        while not self._closed:
            self._drain_requested = False
            if (in_flight := self._state.promotion) is not None:
                outcome = await self._settle_failed_promotion(in_flight)
            else:
                outcome = await self._drain_head()
            if outcome == "refused":
                refusals += 1
                if refusals >= _MAX_REFUSALS:
                    await self._pause()
                    return
            elif outcome == "retry":
                settle_checks += 1
                if (
                    settle_checks >= _MAX_SETTLE_CHECKS
                    and (pending := self._state.promotion) is not None
                ):
                    logger.warning(
                        "A queued prompt could not be verified with the runtime; "
                        "returning it to the paused queue",
                        extra={"session_id": self.session_id},
                    )
                    await self._requeue(pending.item, pause=True)
                    return
            if outcome in {"retry", "refused"}:
                await asyncio.sleep(delay)
                delay = min(delay * 2, _RETRY_MAX_SECONDS)
                continue
            if outcome != "context" and not self._drain_requested:
                # Only loop again after ``started`` or ``stopped`` if
                # ``schedule_drain`` ran during this iteration (e.g. a
                # COMPLETED Turn end arrived before ``finish_promotion``, or a
                # prompt was queued/resumed while ``_drain`` was unwinding). A
                # fast-failing Turn clears ``active_turn_id`` before
                # ``turn_ended(FAILED)`` pauses the queue, so we must not drain
                # again on our own.
                return
            delay = _RETRY_SECONDS
            refusals = 0
            settle_checks = 0

    async def _drain_head(self) -> _Promotion:  # noqa: PLR0911 - one return per reason to wait
        if self._awaiting_turn_end is not None:
            # Waiting for the follower's ``turn_ended`` for the Turn we just
            # started (which pauses on failure or drains on completion).
            return "stopped"
        if (
            self._runtime.active_turn_id() is not None
            or self._ahead_starts
            or self._ahead_turns
        ):
            # A running Turn, or one admitted ahead: its end drains again.
            return "stopped"
        if self._runtime.compacting() or self._runtime.running_shell():
            # No Turn end follows a compaction or a `!` command: its end wakes
            # the drain.
            return "stopped"
        head = self._state.peek_next()
        if head is None:
            return "stopped"
        if (mark := self._state.unsettled_steer(head.id)) is not None:
            return await self._settle_unsettled_steer(mark)
        # The protocol's order: the Turn end, then the queue, then the start.
        await self._host.flush_client_events()
        try:
            await self._host.settle_before_queued_turn(head)
        except Exception:
            logger.info(
                "A queued prompt waits: the Turn it would start was refused",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
            await self._pause()
            return "stopped"
        return await self._promote_head()

    async def _promote_head(self) -> _Promotion:
        in_flight = await self._mark_head_in_flight()
        if in_flight is None:
            return "stopped"
        item = in_flight.item
        await self._publish()
        try:
            turn_id = await self._submit(in_flight)
        except Exception as exc:
            return await self._promotion_failed(in_flight, exc)
        async with self._lock:
            self._state.finish_promotion(item.id)
            if turn_id is not None:
                self._item_by_turn[turn_id] = item.id
                _trim(self._item_by_turn)
                if turn_id not in self._handled_turn_ends:
                    self._awaiting_turn_end = turn_id
            await self._save_quietly()
        if turn_id is None:
            return "context"
        return "started"

    async def _promotion_failed(
        self, in_flight: InFlight, exc: Exception
    ) -> _Promotion:
        refused = isinstance(exc, TurnStartRefused) or (
            isinstance(exc, SessionBackendError) and exc.code in _REFUSED_BEFORE_RUNNING
        )
        if not refused:
            logger.warning(
                "A queued prompt's start failed; checking whether it ran",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
            return await self._settle_failed_promotion(in_flight)
        # Refused before anything ran: back at the front. A locked model pauses;
        # anything else (another Turn, a compaction or a move under way) is
        # tried again, since no Turn end may follow to drain the queue.
        locked = (
            isinstance(exc, SessionBackendError)
            and exc.code is ProtocolErrorCode.FORBIDDEN
        )
        await self._requeue(in_flight.item, pause=locked)
        return "stopped" if locked else "refused"

    async def _mark_head_in_flight(self) -> InFlight | None:
        """Write 1 of a promotion: the head leaves the queue, marked in flight."""
        async with self._lock:
            # Again after the flush and settle: a `!` command may have started
            # meanwhile, and its end drains again.
            if (
                self._runtime.active_turn_id() is not None
                or self._runtime.running_shell()
            ):
                return None
            head = self._state.peek_next()
            if head is not None and self._state.unsettled_steer(head.id):
                # A steer of the head failed meanwhile: check it again first.
                self._drain_requested = True
                return None
            in_flight = self._state.begin_promotion()
            if in_flight is None:
                return None
            item = in_flight.item
            try:
                await self._save()
            except Exception:
                logger.warning(
                    "A queued prompt waits: the queue could not be saved",
                    extra={"session_id": self.session_id},
                    exc_info=True,
                )
                self._state.requeue_promotion(item.id, pause=True)
                await self._publish()
                return None
            entry = item.user_entry
            if entry is not None and entry.entry_id is not None:
                self._item_by_entry[entry.entry_id] = item.id
                _trim(self._item_by_entry)
            return in_flight

    async def _submit(self, in_flight: InFlight) -> str | None:
        item = in_flight.item
        if item.user_entry is None:
            await self._runtime.send_queued_context(item.entries)
            return None
        from vibe.app_server._plugin_mention import is_plugin_hint_context_entry
        from vibe.app_server._skill_invocation import is_invoked_skill_context_entry

        context = tuple(
            entry
            for entry in item.entries
            if not isinstance(entry, TurnUserInputEntry)
            and not is_invoked_skill_context_entry(entry)
            and not is_plugin_hint_context_entry(entry)
        )
        if context:
            # Ahead of the prompt, as the local runtime's queue sent it; once
            # only, even if the start is refused and tried again.
            await self._runtime.send_queued_context(context)
            async with self._lock:
                in_flight = self._state.context_delivered(item.id) or in_flight
                await self._save_quietly()
        started = await self._runtime.start_queued_turn(in_flight.item, in_flight.key)
        return started.turn_id

    async def _requeue(self, item: QueuedItem, *, pause: bool) -> None:
        async with self._lock:
            self._state.requeue_promotion(item.id, pause=pause)
            await self._save_quietly()
        await self._publish()

    async def _settle_failed_promotion(self, in_flight: InFlight) -> _Promotion:
        """The start's outcome is unknown: ask the runtime whether it ran."""
        item = in_flight.item
        try:
            taken = await self._was_taken(item)
        except Exception:
            logger.warning(
                "Could not verify whether the runtime took a queued prompt; will retry",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
            # Cannot tell yet: it keeps its mark, and its slot, until we can.
            return "retry"
        async with self._lock:
            if taken:
                self._state.finish_promotion(item.id)
            else:
                self._state.requeue_promotion(item.id, pause=True)
            await self._save_quietly()
        await self._publish()
        return "started" if taken else "stopped"

    async def _settle_failed_steer(
        self, item: QueuedItem, *, expected_turn_id: str
    ) -> tuple[bool, asyncio.CancelledError | None]:
        """Ask the runtime whether it took a steer into ``expected_turn_id``
        whose reply was lost. Call under the lock. Returns whether it did, and
        the caller's pending cancellation.

        Unless taken, the item keeps its attempt: a retried steer reuses the
        key, so the runtime drops it if it took the first one after all. The
        item stays marked until a promotion checks its steers again, in every
        Turn.
        """
        mark = self._state.mark_unsettled_steer(item, turn_id=expected_turn_id)
        steers = (
            tuple(steer for steer in mark.steers if steer[0] == expected_turn_id)
            if mark is not None
            else ()
        )
        (_, turn_id), cancelled = await _uncancellable(self._try_steered_turn(steers))
        if turn_id is None:
            self._state.release_steer(item.id)
            await self._save_quietly()
        return turn_id is not None, cancelled

    async def _settle_refused_steer(
        self, item: QueuedItem, *, expected_turn_id: str
    ) -> tuple[str | None, asyncio.CancelledError | None]:
        """The runtime refused a steer of ``item``. Call under the lock.
        Returns the earlier Turn the runtime took it into, if any, and the
        caller's pending cancellation.

        Unmarked, the item gets a new attempt. Marked, its earlier Turns have
        ended, so their history is complete: taken, the item is retired; taken
        by none (and not lost in this Turn), the mark is dropped and the item
        gets a new attempt. Otherwise it keeps its key, so the runtime refuses
        it rather than applying it twice.
        """
        mark = self._state.unsettled_steer(item.id)
        if mark is None:
            self._state.abort_steer(item.id)
            await self._save_quietly()
            return None, None
        earlier = tuple(steer for steer in mark.steers if steer[0] != expected_turn_id)
        (checked, landed), cancelled = await _uncancellable(
            self._try_steered_turn(earlier)
        )
        if landed is not None:
            self._state.finish_steer(item, turn_id=landed)
            self._steer_flush_needed += 1
        elif checked and earlier == mark.steers:
            self._state.drop_unsettled_steer(item.id)
            self._state.abort_steer(item.id)
        else:
            self._state.release_steer(item.id)
        await self._save_quietly()
        return landed, cancelled

    async def _try_steered_turn(
        self, steers: tuple[tuple[str, str], ...]
    ) -> tuple[bool, str | None]:
        """``_steered_turn``, bounded. Returns whether the check succeeded,
        and its answer.
        """
        try:
            turn_id = await asyncio.wait_for(
                self._steered_turn(steers), _STEER_CHECK_SECONDS
            )
        except Exception:
            logger.warning(
                "Could not verify whether the runtime took a steered prompt",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
            return False, None
        return True, turn_id

    async def _settle_unsettled_steer(self, mark: UnsettledSteer) -> _Promotion:
        """Before promoting an item whose lost steer was not confirmed, ask
        again: the steered Turn has ended, so its history is complete. A
        promotion uses another key, so the runtime would not drop it.
        """
        queue_item_id = mark.queue_item_id
        try:
            turn_id = await self._steered_turn(mark.steers)
        except Exception:
            logger.warning(
                "Could not verify whether the runtime took a steered prompt; "
                "pausing the queue",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
            async with self._lock:
                # Removed, steered or steered again meanwhile: drain again.
                if self._state.unsettled_steer(queue_item_id) != mark:
                    return "context"
                paused = self._state.pause()
            if paused:
                await self._publish()
            return "stopped"
        cancelled: asyncio.CancelledError | None = None
        async with self._lock:
            if self._state.unsettled_steer(queue_item_id) != mark:
                return "context"
            if turn_id is None:
                self._state.drop_unsettled_steer(queue_item_id)
            else:
                # Even if edited meanwhile: the prompt as steered already ran.
                cancelled = await self._finish_steer_locked(
                    self._state.require(queue_item_id), turn_id=turn_id
                )
            await self._save_quietly()
        if cancelled is not None:
            if turn_id is not None and not self._closed:
                self._spawn(self._publish())
            raise cancelled
        if turn_id is not None:
            await self._publish()
        return "context"

    async def _steered_turn(self, steers: tuple[tuple[str, str], ...]) -> str | None:
        """The Turn the runtime took one of ``steers`` into, if any."""
        for turn_id, entry_id in steers:
            if await self._runtime.steer_taken(entry_id, turn_id):
                return turn_id
        return None

    async def _was_taken(self, item: QueuedItem) -> bool:
        entry = item.user_entry
        if entry is None or entry.entry_id is None:
            return False
        return await self._runtime.was_taken(entry.entry_id, item.id)

    # -- steering into a Turn that only waits ----------------------------------

    def _only_waits(self) -> bool:
        tools = self._running_tools.values()
        return bool(tools) and all(name in WAIT_TOOL_NAMES for name in tools)

    def _schedule_wait_steer(self) -> None:
        if self._closed or not self._only_waits():
            return
        task = self._wait_steer_task
        if task is not None and not task.done():
            return
        self._wait_steer_task = asyncio.ensure_future(self._steer_into_waiting_turn())
        self._wait_steer_task.add_done_callback(_log_failure)

    async def _steer_into_waiting_turn(self) -> None:
        turn_id = self._runtime.active_turn_id()
        head = self._state.peek_next()
        if turn_id is None or head is None or not self._only_waits():
            return
        if head.user_entry is None or any(
            entry.role == "context" for entry in head.entries
        ):
            return
        try:
            await self.steer(head.id, turn_id)
        except SessionBackendError:
            # The Turn ended, or the item was edited or removed meanwhile.
            return

    # -- helpers ---------------------------------------------------------------

    def _reject_compaction(self) -> None:
        if self._runtime.compacting():
            raise _errors.compaction_running()

    async def _run_document[T](self, call: Callable[[], T]) -> T:
        if self._document.blocking:
            return await asyncio.to_thread(call)
        return call()

    async def _pause(self) -> None:
        async with self._lock:
            paused = self._state.pause()
        if paused:
            await self._publish()

    async def _publish_then_drain(self) -> None:
        await self._publish()
        self.schedule_drain()
        # A prompt queued while the Turn only waits joins that Turn.
        self._schedule_wait_steer()

    async def _finish_steer_locked(
        self,
        item: QueuedItem,
        *,
        turn_id: str,
        cancelled: asyncio.CancelledError | None = None,
    ) -> asyncio.CancelledError | None:
        """Flush steered history while ``item`` is still in the public queue,
        then retire it. Call under ``self._lock``.
        """
        if cancelled is None:
            try:
                await self._flush_client_events_for_steer()
            except asyncio.CancelledError as exc:
                cancelled = exc
        self._state.finish_steer(item, turn_id=turn_id)
        if cancelled is not None:
            self._steer_flush_needed += 1
        return cancelled

    async def _flush_client_events_for_steer(self) -> None:
        if self._closed:
            return
        try:
            await self._host.flush_client_events()
        except Exception:
            logger.warning(
                "Could not flush steered history before publishing the queue",
                extra={"session_id": self.session_id},
                exc_info=True,
            )

    async def _publish(self) -> None:
        while not self._closed and self._steer_flush_done < self._steer_flush_needed:
            target = self._steer_flush_needed
            await self._flush_client_events_for_steer()
            self._steer_flush_done = max(self._steer_flush_done, target)
        if not self._closed:
            await self._host.publish(self._state.public)

    async def _save(self) -> None:
        snapshot = self._state.snapshot()
        await self._run_document(lambda: self._document.save(snapshot))

    async def _save_quietly(self) -> None:
        """Save after the runtime acted: a failure cannot undo what it did."""
        try:
            await self._save()
        except Exception:
            logger.warning(
                "The prompt queue could not be saved; the next change retries",
                extra={"session_id": self.session_id},
                exc_info=True,
            )

    async def _save_or_rollback(
        self,
        checkpoint: QueueCheckpoint,
        *,
        on_cancelled: Callable[[], None] | None = None,
    ) -> None:
        try:
            _, cancelled = await _uncancellable(self._save())
        except Exception as exc:
            self._state.rollback(checkpoint)
            raise _errors.storage_failed(self.session_id, str(exc)) from exc
        # The change is saved: the caller learns of its cancellation after,
        # once the follow-up publish/drain is scheduled so the change is not
        # left stranded.
        if cancelled is not None:
            if on_cancelled is not None:
                on_cancelled()
            raise cancelled

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(work)
        self._side_tasks.add(task)
        task.add_done_callback(self._side_tasks.discard)
        task.add_done_callback(_log_failure)


class AheadStart:
    """A Turn start the queue admitted ahead of it, or ``NOT_AHEAD``."""

    def __init__(
        self,
        on_started: Callable[[str], None] | None = None,
        on_abandoned: Callable[[str], None] | None = None,
    ) -> None:
        self._on_started = on_started
        self._on_abandoned = on_abandoned

    def started(self, turn_id: str) -> None:
        if self._on_started is not None:
            self._on_started(turn_id)

    def abandoned(
        self, turn_id: str, then: Callable[[], None] | None
    ) -> Callable[[], None] | None:
        """``then``, the runtime's drop of a Turn whose response is lost,
        preceded by releasing the queue. Without ``then`` the Turn runs anyway
        and keeps holding the queue.
        """
        on_abandoned = self._on_abandoned
        if on_abandoned is None or then is None:
            return then

        def abandon() -> None:
            on_abandoned(turn_id)
            then()

        return abandon


NOT_AHEAD: Final = AheadStart()


def queue_entry_id(queue_item_id: str) -> str:
    """The user entry ID of a queued prompt whose client named none."""
    return f"queue-entry-{queue_item_id}"


def _with_entry_ids(
    entries: list[TurnInputEntry], queue_item_id: str
) -> list[TurnInputEntry]:
    """Every queued user entry has an ID, so its history entry can be found."""
    return [
        entry.model_copy(update={"entry_id": queue_entry_id(queue_item_id)})
        if isinstance(entry, TurnUserInputEntry) and entry.entry_id is None
        else entry
        for entry in entries
    ]


def _digest(request: object) -> str:
    """What a retry with the same idempotency key must match."""
    dump = getattr(request, "model_dump", None)
    value = dump(mode="json", by_alias=True) if callable(dump) else request
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


async def _uncancellable[T](
    work: Coroutine[Any, Any, T],
) -> tuple[T, asyncio.CancelledError | None]:
    """Run ``work`` to its end, even if the caller is cancelled meanwhile.

    Returns its result and the caller's pending cancellation, so the caller
    records the outcome before raising it. An error ``work`` raises comes
    first: it is raised as is.
    """
    task = asyncio.ensure_future(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            cancelled = error
    return task.result(), cancelled


def _trim[V](seen: dict[str, V]) -> None:
    while len(seen) > _REMEMBERED_TURNS:
        del seen[next(iter(seen))]


def _log_failure(task: asyncio.Future[None]) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error("The prompt queue failed", exc_info=error)


__all__ = ["WAIT_TOOL_NAMES", "PromptQueue", "queue_entry_id"]
