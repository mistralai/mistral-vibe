"""The prompt queue's rules for one root Session: pure, with no I/O.

FIFO order, no merging, a size limit, at most one edit at a time, a pause the
client lifts, and the receipts that make retried requests safe. The item being
promoted or steered is marked in flight until the runtime took it, so a crash
in between can tell, on restore, whether it ran.

``snapshot`` gives the form ``QueueDocument`` persists; ``restore`` rebuilds a
queue from it, paused when it holds items.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal
from uuid import uuid4

from vibe.app_server._plugin_mention import is_plugin_hint_context_entry
from vibe.app_server._prompt_queue import _errors
from vibe.app_server._skill_invocation import is_invoked_skill_context_entry
from vibe.app_server.models import (
    TURN_QUEUE_MAX_ITEMS,
    PublicQueuedTurn,
    PublicTurnQueue,
    PublicTurnQueueEditState,
    TurnInputEntry,
    TurnUserInputEntry,
)

type InFlightKind = Literal["promotion", "steer"]

RECEIPTS_KEPT_PER_KIND = 64
"""Receipts kept for each kind of request, both live and on restore."""


@dataclass(frozen=True, slots=True)
class QueuedItem:
    """One queued prompt: its public form and the prepared entries it runs with.

    ``entries`` are the prepared entries (skill bodies, mentioned files, image
    descriptions); ``public`` is what clients see. ``attempt`` numbers each
    submission to the runtime, since a refused submission key cannot be reused.
    """

    public: PublicQueuedTurn
    entries: tuple[TurnInputEntry, ...]
    idempotency_key: str | None = None
    attempt: int = 1

    @property
    def id(self) -> str:
        return self.public.id

    @property
    def user_entry(self) -> TurnUserInputEntry | None:
        return next(
            (entry for entry in self.entries if isinstance(entry, TurnUserInputEntry)),
            None,
        )


@dataclass(frozen=True, slots=True)
class InFlight:
    """An item whose user entry is being submitted to the runtime."""

    kind: InFlightKind
    item: QueuedItem
    key: str
    expected_turn_id: str | None = None


@dataclass(frozen=True, slots=True)
class EnqueueReceipt:
    params_digest: str
    queue_item_id: str


@dataclass(frozen=True, slots=True)
class EditSaveReceipt:
    edit_id: str
    params_digest: str
    queue_item_id: str


@dataclass(frozen=True, slots=True)
class SteerReceipt:
    queue_item_id: str
    turn_id: str


@dataclass(frozen=True, slots=True)
class UnsettledSteer:
    """The steers of a queued item whose replies were lost and the runtime
    did not confirm: each ``(turn_id, entry_id)`` it may have taken.
    """

    queue_item_id: str
    steers: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class Edit:
    queue_item_id: str
    edit_id: str


@dataclass(frozen=True, slots=True)
class QueueSnapshot:
    """What survives a restart: no pause flag and no edit."""

    items: tuple[QueuedItem, ...] = ()
    promotion: InFlight | None = None
    steer: InFlight | None = None
    enqueue_receipts: tuple[tuple[str, EnqueueReceipt], ...] = ()
    edit_save_receipts: tuple[tuple[str, EditSaveReceipt], ...] = ()
    steer_receipts: tuple[SteerReceipt, ...] = ()
    unsettled_steers: tuple[UnsettledSteer, ...] = ()

    @property
    def empty(self) -> bool:
        return not (
            self.items
            or self.promotion
            or self.steer
            or self.enqueue_receipts
            or self.edit_save_receipts
            or self.steer_receipts
        )


@dataclass(slots=True)
class QueueCheckpoint:
    items: list[QueuedItem]
    paused: bool
    edit: Edit | None
    finished_edit_ids: OrderedDict[str, None]
    enqueue: OrderedDict[str, EnqueueReceipt]
    edit_save: OrderedDict[str, EditSaveReceipt]
    steer_receipts: OrderedDict[str, SteerReceipt]
    unsettled_steers: dict[str, UnsettledSteer]
    promotion: InFlight | None
    steer: InFlight | None


@dataclass(frozen=True, slots=True)
class Added:
    item: QueuedItem
    duplicate: bool


class QueueState:  # noqa: PLR0904 - one cohesive set of queue rules
    """The queued prompts of one root Session, and their receipts."""

    def __init__(
        self,
        *,
        max_items: int = TURN_QUEUE_MAX_ITEMS,
        new_id: Callable[[], str] | None = None,
    ) -> None:
        if max_items < 1:
            raise ValueError("max_items must be positive")
        self.max_items = max_items
        self._new_id = new_id or (lambda: str(uuid4()))
        self._items: list[QueuedItem] = []
        self._paused = False
        self._edit: Edit | None = None
        self._finished_edit_ids: OrderedDict[str, None] = OrderedDict()
        self._enqueue: OrderedDict[str, EnqueueReceipt] = OrderedDict()
        self._edit_save: OrderedDict[str, EditSaveReceipt] = OrderedDict()
        self._steer_receipts: OrderedDict[str, SteerReceipt] = OrderedDict()
        # At most one per queued item: dropped when the item leaves the queue.
        self._unsettled_steers: dict[str, UnsettledSteer] = {}
        self._promotion: InFlight | None = None
        self._steer: InFlight | None = None

    @classmethod
    def restore(
        cls,
        snapshot: QueueSnapshot,
        *,
        max_items: int = TURN_QUEUE_MAX_ITEMS,
        new_id: Callable[[], str] | None = None,
    ) -> QueueState:
        """A queue rebuilt from ``snapshot``, paused when it holds items.

        In-flight items must be settled first (``settle_in_flight``).
        """
        if snapshot.promotion is not None or snapshot.steer is not None:
            raise ValueError("settle in-flight items before restoring the queue")
        state = cls(max_items=max_items, new_id=new_id)
        state._items = list(snapshot.items)
        state._paused = bool(state._items)
        state._enqueue = OrderedDict(snapshot.enqueue_receipts)
        state._edit_save = OrderedDict(snapshot.edit_save_receipts)
        state._steer_receipts = OrderedDict(
            (receipt.queue_item_id, receipt) for receipt in snapshot.steer_receipts
        )
        state._unsettled_steers = {
            mark.queue_item_id: mark
            for mark in snapshot.unsettled_steers
            if state._index_of(mark.queue_item_id) is not None
        }
        return state

    def snapshot(self) -> QueueSnapshot:
        return QueueSnapshot(
            items=tuple(self._items),
            promotion=self._promotion,
            steer=self._steer,
            enqueue_receipts=_most_recent(self._enqueue),
            edit_save_receipts=_most_recent(self._edit_save),
            steer_receipts=tuple(
                receipt for _key, receipt in _most_recent(self._steer_receipts)
            ),
            unsettled_steers=tuple(self._unsettled_steers.values()),
        )

    def checkpoint(self) -> QueueCheckpoint:
        return QueueCheckpoint(
            items=list(self._items),
            paused=self._paused,
            edit=self._edit,
            finished_edit_ids=OrderedDict(self._finished_edit_ids),
            enqueue=OrderedDict(self._enqueue),
            edit_save=OrderedDict(self._edit_save),
            steer_receipts=OrderedDict(self._steer_receipts),
            unsettled_steers=dict(self._unsettled_steers),
            promotion=self._promotion,
            steer=self._steer,
        )

    def rollback(self, checkpoint: QueueCheckpoint) -> None:
        self._items = list(checkpoint.items)
        self._paused = checkpoint.paused
        self._edit = checkpoint.edit
        self._finished_edit_ids = OrderedDict(checkpoint.finished_edit_ids)
        self._enqueue = OrderedDict(checkpoint.enqueue)
        self._edit_save = OrderedDict(checkpoint.edit_save)
        self._steer_receipts = OrderedDict(checkpoint.steer_receipts)
        self._unsettled_steers = dict(checkpoint.unsettled_steers)
        self._promotion = checkpoint.promotion
        self._steer = checkpoint.steer

    def new_item_id(self) -> str:
        return self._new_id()

    # -- reads ---------------------------------------------------------------

    @property
    def public(self) -> PublicTurnQueue:
        return PublicTurnQueue(
            items=[item.public for item in self._items],
            paused=self._paused,
            max_items=self.max_items,
            editing=(
                PublicTurnQueueEditState(queue_item_id=self._edit.queue_item_id)
                if self._edit is not None
                else None
            ),
        )

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def items(self) -> tuple[QueuedItem, ...]:
        return tuple(self._items)

    @property
    def promotion(self) -> InFlight | None:
        return self._promotion

    @property
    def steer(self) -> InFlight | None:
        return self._steer

    @property
    def holds_items(self) -> bool:
        """Items wait, or a promotion not settled yet may come back."""
        return bool(self._items) or self._promotion is not None

    @property
    def in_flight(self) -> bool:
        return self._promotion is not None or self._steer is not None

    def peek_next(self) -> QueuedItem | None:
        if self._paused or not self._items or self._promotion is not None:
            return None
        head = self._items[0]
        if self._edit is not None and self._edit.queue_item_id == head.id:
            return None
        return head

    # -- client changes ------------------------------------------------------

    def enqueue(
        self,
        entries: tuple[TurnInputEntry, ...],
        *,
        idempotency_key: str | None,
        params_digest: str,
        created_at: int,
        item_id: str | None = None,
    ) -> Added:
        if idempotency_key is not None:
            receipt = self._enqueue.get(idempotency_key)
            if receipt is not None:
                if receipt.params_digest != params_digest:
                    raise _errors.idempotency_conflict(idempotency_key)
                existing = self._find(receipt.queue_item_id) or self._receipt_item(
                    receipt.queue_item_id, entries, created_at
                )
                return Added(existing, duplicate=True)
        # A promotion holds its slot until it is settled.
        if len(self._items) + (self._promotion is not None) >= self.max_items:
            raise _errors.queue_full(self.max_items)
        item = QueuedItem(
            public=PublicQueuedTurn(
                id=item_id or self._new_id(),
                created_at=created_at,
                entries=list(entries),
            ),
            entries=entries,
            idempotency_key=idempotency_key,
        )
        self._items.append(item)
        if idempotency_key is not None:
            _remember(
                self._enqueue,
                idempotency_key,
                EnqueueReceipt(params_digest=params_digest, queue_item_id=item.id),
            )
        return Added(item, duplicate=False)

    def replace(
        self,
        queue_item_id: str,
        entries: tuple[TurnInputEntry, ...],
        *,
        idempotency_key: str | None,
        params_digest: str,
    ) -> Added:
        self._reject_edit_conflict(queue_item_id)
        return self._replace(
            queue_item_id,
            entries,
            idempotency_key=idempotency_key,
            params_digest=params_digest,
        )

    def start_edit(self, queue_item_id: str, edit_id: str) -> Edit:
        if edit_id in self._finished_edit_ids:
            raise _errors.edit_conflict(queue_item_id)
        self.require(queue_item_id)
        edit = self._edit
        if edit is not None and (
            edit.queue_item_id != queue_item_id or edit.edit_id != edit_id
        ):
            raise _errors.edit_conflict(queue_item_id)
        self._edit = Edit(queue_item_id=queue_item_id, edit_id=edit_id)
        return self._edit

    def edit_save_receipt(self, idempotency_key: str) -> EditSaveReceipt | None:
        return self._edit_save.get(idempotency_key)

    def save_edit(
        self,
        queue_item_id: str,
        edit_id: str,
        entries: tuple[TurnInputEntry, ...],
        *,
        idempotency_key: str,
        params_digest: str,
    ) -> Added:
        edit = self._edit
        if (
            edit is None
            or edit.queue_item_id != queue_item_id
            or edit.edit_id != edit_id
        ):
            raise _errors.edit_conflict(queue_item_id)
        added = self._replace(
            queue_item_id, entries, idempotency_key=None, params_digest=params_digest
        )
        self._edit = None
        _remember(self._finished_edit_ids, edit_id, None)
        _remember(
            self._edit_save,
            idempotency_key,
            EditSaveReceipt(
                edit_id=edit_id,
                params_digest=params_digest,
                queue_item_id=added.item.id,
            ),
        )
        return added

    def cancel_edit(self, queue_item_id: str, edit_id: str) -> bool:
        if edit_id in self._finished_edit_ids:
            return False
        edit = self._edit
        if edit is None:
            return False
        if edit.queue_item_id != queue_item_id or edit.edit_id != edit_id:
            raise _errors.edit_conflict(queue_item_id)
        self._edit = None
        _remember(self._finished_edit_ids, edit_id, None)
        return True

    def abandon_edit(self, queue_item_id: str, edit_id: str) -> bool:
        """Drop an edit whose client went away, and pause the queue."""
        edit = self._edit
        if (
            edit is not None
            and edit.edit_id == edit_id
            and edit.queue_item_id != queue_item_id
        ):
            return False
        # A start still in transit must not bring the edit back.
        _remember(self._finished_edit_ids, edit_id, None)
        if edit is None or edit.edit_id != edit_id:
            return False
        self._edit = None
        self.pause()
        return True

    def abandon_active_edit(self) -> bool:
        edit = self._edit
        if edit is None:
            return False
        return self.abandon_edit(edit.queue_item_id, edit.edit_id)

    def remove(self, queue_item_id: str) -> bool:
        self._reject_edit_conflict(queue_item_id)
        index = self._index_of(queue_item_id)
        if index is None:
            return False
        self._items.pop(index)
        self._unsettled_steers.pop(queue_item_id, None)
        self._reset_pause_if_empty()
        return True

    def pause(self) -> bool:
        if not self._items or self._paused:
            return False
        self._paused = True
        return True

    def resume(self) -> bool:
        if not self._paused:
            return False
        self._paused = False
        return True

    # -- promotion -----------------------------------------------------------

    def begin_promotion(self) -> InFlight | None:
        """Take the next item off the queue and mark it in flight."""
        head = self.peek_next()
        if head is None:
            return None
        self._items.pop(0)
        self._unsettled_steers.pop(head.id, None)
        self._reset_pause_if_empty()
        self._promotion = InFlight(
            kind="promotion", item=head, key=promotion_key(head.id, head.attempt)
        )
        return self._promotion

    def finish_promotion(self, queue_item_id: str) -> bool:
        """The runtime took the promoted item: it leaves the queue for good."""
        promotion = self._promotion
        if promotion is None or promotion.item.id != queue_item_id:
            return False
        self._promotion = None
        return True

    def context_delivered(self, queue_item_id: str) -> InFlight | None:
        """The promoted item's plain context reached the model: drop it so a
        retried start does not send it again, while keeping invoked-skill
        context that travels with the prompt's start.
        """
        promotion = self._promotion
        if promotion is None or promotion.item.id != queue_item_id:
            return None
        from vibe.app_server._skill_invocation import is_invoked_skill_context_entry

        item = promotion.item
        entries = tuple(
            e
            for e in item.entries
            if isinstance(e, TurnUserInputEntry) or is_invoked_skill_context_entry(e)
        )
        self._promotion = replace(promotion, item=replace(item, entries=entries))
        return self._promotion

    def requeue_promotion(self, queue_item_id: str, *, pause: bool) -> bool:
        """The runtime never took it: back at the front, with a new attempt."""
        promotion = self._promotion
        if promotion is None or promotion.item.id != queue_item_id:
            return False
        self._promotion = None
        item = promotion.item
        self._items.insert(0, replace(item, attempt=item.attempt + 1))
        if pause:
            self._paused = True
        return True

    # -- queued steer --------------------------------------------------------

    def steer_receipt(self, queue_item_id: str) -> SteerReceipt | None:
        return self._steer_receipts.get(queue_item_id)

    def require_steerable(self, queue_item_id: str) -> QueuedItem:
        self._reject_edit_conflict(queue_item_id)
        item = self.require(queue_item_id)
        if any(
            entry.role == "context"
            and not is_invoked_skill_context_entry(entry)
            and not is_plugin_hint_context_entry(entry)
            for entry in item.entries
        ):
            raise _errors.not_steerable(
                "Queued steering does not support context entries"
            )
        if item.user_entry is None:
            raise _errors.not_steerable("Queued steering requires user content")
        return item

    def begin_steer(self, item: QueuedItem, *, expected_turn_id: str) -> InFlight:
        if self._steer is not None:
            raise RuntimeError(
                f"a queued item is already being steered: {self._steer.item.id}"
            )
        self._steer = InFlight(
            kind="steer",
            item=item,
            key=steer_key(item.id, item.attempt),
            expected_turn_id=expected_turn_id,
        )
        return self._steer

    def finish_steer(self, item: QueuedItem, *, turn_id: str) -> SteerReceipt:
        """The runtime took the steered item: retire it and keep its receipt."""
        index = self._index_of(item.id)
        if index is not None:
            self._items.pop(index)
        if self._steer is not None and self._steer.item.id == item.id:
            self._steer = None
        self._unsettled_steers.pop(item.id, None)
        self._reset_pause_if_empty()
        receipt = SteerReceipt(queue_item_id=item.id, turn_id=turn_id)
        _remember(self._steer_receipts, item.id, receipt)
        return receipt

    def abort_steer(self, queue_item_id: str) -> None:
        """The runtime refused the steer: the item keeps its place, with a new
        attempt.
        """
        self.release_steer(queue_item_id)
        index = self._index_of(queue_item_id)
        if index is not None:
            item = self._items[index]
            self._items[index] = replace(item, attempt=item.attempt + 1)

    def release_steer(self, queue_item_id: str) -> None:
        """The steer may have reached the runtime: the item keeps its place
        and its attempt, so a retry reuses the key the runtime dedupes on.
        """
        if self._steer is not None and self._steer.item.id == queue_item_id:
            self._steer = None

    def unsettled_steer(self, queue_item_id: str) -> UnsettledSteer | None:
        return self._unsettled_steers.get(queue_item_id)

    def mark_unsettled_steer(
        self, item: QueuedItem, *, turn_id: str
    ) -> UnsettledSteer | None:
        """The runtime may have taken ``item``'s steer into ``turn_id``: keep
        what it carried until the item is steered, removed or checked.
        """
        mark = self._unsettled_steers.get(item.id)
        steers = mark.steers if mark is not None else ()
        entry = item.user_entry
        if entry is not None and entry.entry_id is not None:
            steer = (turn_id, entry.entry_id)
            if steer not in steers:
                steers = (*steers, steer)
        if not steers:
            return None
        mark = UnsettledSteer(queue_item_id=item.id, steers=steers)
        self._unsettled_steers[item.id] = mark
        return mark

    def drop_unsettled_steer(self, queue_item_id: str) -> None:
        """The runtime took none of the item's lost steers."""
        self._unsettled_steers.pop(queue_item_id, None)

    def holds(self, item: QueuedItem) -> bool:
        """Whether ``item`` is still queued, unchanged."""
        index = self._index_of(item.id)
        return index is not None and self._items[index] is item

    # -- helpers -------------------------------------------------------------

    def require(self, queue_item_id: str) -> QueuedItem:
        item = self._find(queue_item_id)
        if item is None:
            raise _errors.item_not_found(queue_item_id)
        return item

    def _find(self, queue_item_id: str) -> QueuedItem | None:
        index = self._index_of(queue_item_id)
        return None if index is None else self._items[index]

    def _index_of(self, queue_item_id: str) -> int | None:
        return next(
            (
                index
                for index, item in enumerate(self._items)
                if item.id == queue_item_id
            ),
            None,
        )

    def _receipt_item(
        self, queue_item_id: str, entries: tuple[TurnInputEntry, ...], created_at: int
    ) -> QueuedItem:
        """A retried enqueue whose item already left the queue: same answer."""
        return QueuedItem(
            public=PublicQueuedTurn(
                id=queue_item_id, created_at=created_at, entries=list(entries)
            ),
            entries=(),
        )

    def _reject_edit_conflict(self, queue_item_id: str) -> None:
        edit = self._edit
        if edit is not None and edit.queue_item_id == queue_item_id:
            raise _errors.edit_conflict(queue_item_id)

    def _replace(
        self,
        queue_item_id: str,
        entries: tuple[TurnInputEntry, ...],
        *,
        idempotency_key: str | None,
        params_digest: str,
    ) -> Added:
        index = self._index_of(queue_item_id)
        if index is None:
            raise _errors.item_not_found(queue_item_id)
        if idempotency_key is not None:
            receipt = self._enqueue.get(idempotency_key)
            if receipt is not None:
                if (
                    receipt.params_digest != params_digest
                    or receipt.queue_item_id != queue_item_id
                ):
                    raise _errors.idempotency_conflict(idempotency_key)
                return Added(self._items[index], duplicate=True)
        previous = self._items[index]
        item = replace(
            previous,
            public=previous.public.model_copy(update={"entries": list(entries)}),
            entries=entries,
            idempotency_key=idempotency_key or previous.idempotency_key,
        )
        self._items[index] = item
        if self._steer is not None and self._steer.item.id == queue_item_id:
            self._steer = None
        if idempotency_key is not None:
            _remember(
                self._enqueue,
                idempotency_key,
                EnqueueReceipt(
                    params_digest=params_digest, queue_item_id=queue_item_id
                ),
            )
        return Added(item, duplicate=False)

    def _reset_pause_if_empty(self) -> None:
        if not self._items:
            self._paused = False
            self._edit = None


def settle_in_flight(
    snapshot: QueueSnapshot, taken: Callable[[InFlight], bool]
) -> QueueSnapshot:
    """Settle the items a stopped process was submitting to the runtime.

    ``taken`` answers whether the runtime took an in-flight item. A taken item
    leaves the queue (a steer keeps its receipt); any other keeps its place,
    with a new attempt: a promotion goes back to the front, a steered item
    never left the queue.
    """
    items = list(snapshot.items)
    steer_receipts = list(snapshot.steer_receipts)
    unsettled_steers = list(snapshot.unsettled_steers)
    promotion = snapshot.promotion
    if promotion is not None and not taken(promotion):
        items.insert(0, replace(promotion.item, attempt=promotion.item.attempt + 1))
    steer = snapshot.steer
    if steer is not None:
        index = next(
            (i for i, item in enumerate(items) if item.id == steer.item.id), None
        )
        if taken(steer):
            if index is not None:
                items.pop(index)
            unsettled_steers = [
                mark for mark in unsettled_steers if mark.queue_item_id != steer.item.id
            ]
            steer_receipts = [
                receipt
                for receipt in steer_receipts
                if receipt.queue_item_id != steer.item.id
            ]
            steer_receipts.append(
                SteerReceipt(
                    queue_item_id=steer.item.id, turn_id=steer.expected_turn_id or ""
                )
            )
        elif index is not None:
            items[index] = replace(items[index], attempt=items[index].attempt + 1)
    return QueueSnapshot(
        items=tuple(items),
        enqueue_receipts=snapshot.enqueue_receipts,
        edit_save_receipts=snapshot.edit_save_receipts,
        steer_receipts=tuple(steer_receipts[-RECEIPTS_KEPT_PER_KIND:]),
        unsettled_steers=tuple(unsettled_steers),
    )


def promotion_key(queue_item_id: str, attempt: int) -> str:
    """The runtime command key of one promotion attempt.

    The first attempt keeps the key the local runtime's queue used, so a
    queue document either owner wrote reads the same way.
    """
    base = f"queue-{queue_item_id}"
    return base if attempt == 1 else f"{base}:{attempt}"


def steer_key(queue_item_id: str, attempt: int) -> str:
    base = f"queue-steer:{queue_item_id}"
    return base if attempt == 1 else f"{base}:{attempt}"


def _remember[V](receipts: OrderedDict[str, V], key: str, value: V) -> None:
    receipts[key] = value
    receipts.move_to_end(key)
    while len(receipts) > RECEIPTS_KEPT_PER_KIND:
        receipts.popitem(last=False)


def _most_recent[V](receipts: OrderedDict[str, V]) -> tuple[tuple[str, V], ...]:
    return tuple(list(receipts.items())[-RECEIPTS_KEPT_PER_KIND:])


__all__ = [
    "RECEIPTS_KEPT_PER_KIND",
    "Added",
    "Edit",
    "EditSaveReceipt",
    "EnqueueReceipt",
    "InFlight",
    "InFlightKind",
    "QueueCheckpoint",
    "QueueSnapshot",
    "QueueState",
    "QueuedItem",
    "SteerReceipt",
    "UnsettledSteer",
    "promotion_key",
    "settle_in_flight",
    "steer_key",
]
