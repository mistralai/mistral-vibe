"""In-memory per-attachment runtime generation fencing, delivery receipts, and direct steer events."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import secrets
from typing import Any, Final, Literal

from pydantic import JsonValue

from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.events import AppServerEvent, TurnCompleted, TurnSteered
from vibe.app_server.models import (
    PublicMessageEntry,
    PublicSessionState,
    PublicTurnStatus,
)
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
    TurnSteerResponse,
)

MAX_DELIVERY_RECEIPTS: Final[int] = 256

_DEFINITE_STEER_REJECTION_CODES = frozenset({
    ProtocolErrorCode.CONFLICT,
    ProtocolErrorCode.INVALID_PARAMS,
    ProtocolErrorCode.NOT_FOUND,
    ProtocolErrorCode.STALE_RUNTIME_GENERATION,
    ProtocolErrorCode.STALE_TURN,
})


def is_definite_steer_rejection(exc: BaseException) -> bool:
    """Return True only when an exception proves the runtime rejected the steer."""
    return (
        isinstance(exc, SessionBackendError)
        and exc.code in _DEFINITE_STEER_REJECTION_CODES
    )


def runtime_generation_mismatch_message(
    session_id: str, expected: str, active: str | None
) -> str:
    return (
        f"Session runtime generation mismatch for {session_id}: "
        f"expected {expected}, active {active}"
    )


def runtime_generation_mismatch_data(
    session_id: str, expected: str, active: str | None
) -> dict[str, JsonValue]:
    return {
        "sessionId": session_id,
        "expectedRuntimeGeneration": expected,
        "activeRuntimeGeneration": active,
    }


def require_runtime_generation(
    session_id: str, active: str | None, expected: str | None
) -> None:
    """Fail closed with STALE_RUNTIME_GENERATION when expected mismatches active."""
    if expected is None or (active is not None and expected == active):
        return
    raise SessionBackendError(
        ProtocolErrorCode.STALE_RUNTIME_GENERATION,
        runtime_generation_mismatch_message(session_id, expected, active),
        runtime_generation_mismatch_data(session_id, expected, active),
    )


def _minted_message_entry_id(session_id: str, idempotency_key: str | None) -> str:
    """Mint a message entry id matching the Session API transport convention."""
    if idempotency_key is None:
        return f"message-{secrets.token_hex(12)}"
    digest = hashlib.sha256(f"{session_id}\0{idempotency_key}".encode()).hexdigest()
    return f"message-{digest[:24]}"


def strip_delivery_envelope[ParamsT: TurnStartParams | TurnSteerParams](
    params: ParamsT,
) -> ParamsT:
    """Clear app-server envelope fields before fingerprinting in the local runtime."""
    if params.delivery_id is None and params.expected_runtime_generation is None:
        return params
    return params.model_copy(
        update={"delivery_id": None, "expected_runtime_generation": None}
    )


def with_message_entry_id[ParamsT: TurnStartParams | TurnSteerParams](
    session_id: str, params: ParamsT
) -> ParamsT:
    """Populate client_user_message_id when absent or blank so receipts match history."""
    if isinstance(params, TurnStartParams) and (
        params.injected or isinstance(params, ContextTurnStartParams)
    ):
        return params
    if (
        params.client_user_message_id is not None
        and params.client_user_message_id.strip()
    ):
        return params
    entry_id = _minted_message_entry_id(session_id, params.idempotency_key)
    return params.model_copy(update={"client_user_message_id": entry_id})


def start_input_entry_id(params: TurnStartParams) -> str | None:
    if params.injected or isinstance(params, ContextTurnStartParams):
        return None
    return params.client_user_message_id


@dataclass(frozen=True, slots=True)
class _DeliveryReceipt:
    kind: Literal["turn/start", "turn/steer"]
    response: TurnStartResponse | TurnSteerResponse


@dataclass(frozen=True, slots=True)
class _AmbiguousSteer:
    turn_id: str
    message_entry_id: str
    delivery_id: str | None


def _receipt_entry_id(receipt: _DeliveryReceipt) -> str | None:
    if isinstance(receipt.response, TurnStartResponse):
        return receipt.response.turn.input_entry_id
    return receipt.response.message_entry_id


class SessionDeliveryReceipts:
    """Bounded in-memory per-attachment delivery receipt correlation and key dedupe."""

    def __init__(self, *, max_entries: int = MAX_DELIVERY_RECEIPTS) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._max_entries = max_entries
        self._receipts: OrderedDict[str, _DeliveryReceipt] = OrderedDict()
        self._ambiguous_steers: OrderedDict[str, _AmbiguousSteer] = OrderedDict()
        self._entry_delivery_ids: OrderedDict[str, str] = OrderedDict()
        self._claimed_entries: OrderedDict[str, object] = OrderedDict()
        self._in_flight_claims: dict[str, Literal["turn/start", "turn/steer"]] = {}
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._key_lock_waiters: dict[str, int] = {}

    @property
    def entry_delivery_ids(self) -> Mapping[str, str]:
        return self._entry_delivery_ids

    def _is_protected_key(self, key: object) -> bool:
        return isinstance(key, str) and key in self._in_flight_claims

    def _touch_entry(self, entry_id: str | None) -> None:
        if entry_id is None:
            return
        if entry_id in self._claimed_entries:
            self._claimed_entries.move_to_end(entry_id)
        if entry_id in self._entry_delivery_ids:
            self._entry_delivery_ids.move_to_end(entry_id)

    def _evict_receipts(self, *, protect: str | None = None) -> None:
        while len(self._receipts) > self._max_entries:
            victim = next(
                (
                    key
                    for key in self._receipts
                    if key != protect and not self._is_protected_key(key)
                ),
                None,
            )
            if victim is None:
                return
            evicted = self._receipts.pop(victim)
            entry_id = _receipt_entry_id(evicted)
            if entry_id is not None:
                if self._claimed_entries.get(entry_id) == victim:
                    self._claimed_entries.pop(entry_id, None)
                self._entry_delivery_ids.pop(entry_id, None)

    def _evict_ambiguous_steers(self, *, protect: str | None = None) -> None:
        while len(self._ambiguous_steers) > self._max_entries:
            victim = next(
                (
                    key
                    for key in self._ambiguous_steers
                    if key != protect and not self._is_protected_key(key)
                ),
                None,
            )
            if victim is None:
                return
            evicted = self._ambiguous_steers.pop(victim)
            if self._claimed_entries.get(evicted.message_entry_id) == victim:
                self._claimed_entries.pop(evicted.message_entry_id, None)
            self._entry_delivery_ids.pop(evicted.message_entry_id, None)

    def _evict_claimed_entries(self, *, protect: str | None = None) -> None:
        while len(self._claimed_entries) > self._max_entries:
            victim = next(
                (
                    entry_id
                    for entry_id, owner in self._claimed_entries.items()
                    if entry_id != protect
                    and not self._is_protected_key(owner)
                    and not (isinstance(owner, str) and owner in self._ambiguous_steers)
                ),
                None,
            )
            if victim is None:
                return
            owner = self._claimed_entries.pop(victim)
            self._entry_delivery_ids.pop(victim, None)
            if isinstance(owner, str):
                receipt = self._receipts.get(owner)
                if receipt is not None and _receipt_entry_id(receipt) == victim:
                    self._receipts.pop(owner, None)

    def _evict_entry_delivery_ids(self, *, protect: str | None = None) -> None:
        while len(self._entry_delivery_ids) > self._max_entries:
            victim = next(
                (
                    entry_id
                    for entry_id in self._entry_delivery_ids
                    if entry_id != protect
                    and not self._is_protected_key(self._claimed_entries.get(entry_id))
                    and not (
                        isinstance(owner := self._claimed_entries.get(entry_id), str)
                        and owner in self._ambiguous_steers
                    )
                ),
                None,
            )
            if victim is None:
                return
            self._entry_delivery_ids.pop(victim, None)

    @asynccontextmanager
    async def serialize_key(
        self, key: str | None, kind: Literal["turn/start", "turn/steer"]
    ) -> AsyncIterator[None]:
        """Serialize same-key calls and reject concurrent cross-method reuse."""
        if key is None:
            yield
            return
        if (claimed := self._in_flight_claims.get(key)) is not None and claimed != kind:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Delivery key {key!r} is already in flight for {claimed}",
            )
        lock = self._key_locks.setdefault(key, asyncio.Lock())
        self._key_lock_waiters[key] = self._key_lock_waiters.get(key, 0) + 1
        try:
            async with lock:
                if (
                    claimed := self._in_flight_claims.get(key)
                ) is not None and claimed != kind:
                    raise SessionBackendError(
                        ProtocolErrorCode.CONFLICT,
                        f"Delivery key {key!r} is already in flight for {claimed}",
                    )
                self._in_flight_claims[key] = kind
                try:
                    yield
                finally:
                    if self._in_flight_claims.get(key) == kind:
                        self._in_flight_claims.pop(key, None)
        finally:
            remaining = self._key_lock_waiters.get(key, 1) - 1
            if remaining <= 0:
                self._key_lock_waiters.pop(key, None)
                if self._key_locks.get(key) is lock and not lock.locked():
                    self._key_locks.pop(key, None)
            else:
                self._key_lock_waiters[key] = remaining

    def claim_entry(self, entry_id: str | None, *, key: str | None) -> bool:
        """Reserve ``entry_id`` for this delivery, rejecting reuse by another message."""
        if entry_id is None:
            return False
        existing = self._claimed_entries.get(entry_id)
        if existing is not None:
            if key is not None and existing == key:
                self._claimed_entries.move_to_end(entry_id)
                return False
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Message entry id {entry_id!r} is already claimed by another delivery",
            )
        self._claimed_entries[entry_id] = key if key is not None else object()
        self._claimed_entries.move_to_end(entry_id)
        self._evict_claimed_entries(protect=entry_id)
        return True

    def release_entry_claim(self, entry_id: str | None) -> None:
        if entry_id is not None:
            self._claimed_entries.pop(entry_id, None)

    def record_entry_delivery_id(
        self, entry_id: str | None, delivery_id: str | None
    ) -> bool:
        if entry_id is None or delivery_id is None:
            return False
        if entry_id in self._entry_delivery_ids:
            self._entry_delivery_ids.move_to_end(entry_id)
            return False
        self._entry_delivery_ids[entry_id] = delivery_id
        self._entry_delivery_ids.move_to_end(entry_id)
        self._evict_entry_delivery_ids(protect=entry_id)
        return True

    def forget_entry_delivery_id(self, entry_id: str | None) -> None:
        if entry_id is not None:
            self._entry_delivery_ids.pop(entry_id, None)

    def lookup_start(
        self, params: TurnStartParams, *, last_event_id: int
    ) -> TurnStartResponse | None:
        key = params.idempotency_key
        if key is None:
            return None
        if key in self._ambiguous_steers:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Delivery key {key!r} is pending for turn/steer",
            )
        receipt = self._receipts.get(key)
        if receipt is None:
            return None
        if receipt.kind != "turn/start" or not isinstance(
            receipt.response, TurnStartResponse
        ):
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Delivery key {key!r} was already accepted for {receipt.kind}",
            )
        self._receipts.move_to_end(key)
        self._touch_entry(_receipt_entry_id(receipt))
        return receipt.response.model_copy(
            update={
                "last_event_id": last_event_id,
                "delivery_id": params.delivery_id or receipt.response.delivery_id,
            }
        )

    def record_start(self, key: str | None, response: TurnStartResponse) -> bool:
        entry_id = response.turn.input_entry_id
        if entry_id is not None:
            if entry_id not in self._claimed_entries:
                self._claimed_entries[entry_id] = key if key is not None else object()
            self._claimed_entries.move_to_end(entry_id)
            self._evict_claimed_entries(protect=entry_id)
        added_entry = self.record_entry_delivery_id(entry_id, response.delivery_id)
        if key is not None:
            self._receipts[key] = _DeliveryReceipt("turn/start", response)
            self._receipts.move_to_end(key)
            self._evict_receipts(protect=key)
        return added_entry

    def forget_start(
        self,
        key: str | None,
        entry_id: str | None,
        *,
        added_entry: bool,
        release_claim: bool = False,
    ) -> None:
        if key is not None:
            self._receipts.pop(key, None)
        if added_entry:
            self.forget_entry_delivery_id(entry_id)
        if release_claim:
            self.release_entry_claim(entry_id)

    def lookup_steer(
        self, params: TurnSteerParams, *, last_event_id: int
    ) -> TurnSteerResponse | None:
        key = params.idempotency_key
        if key is None:
            return None
        receipt = self._receipts.get(key)
        if receipt is None:
            return None
        if receipt.kind != "turn/steer" or not isinstance(
            receipt.response, TurnSteerResponse
        ):
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Delivery key {key!r} was already accepted for {receipt.kind}",
            )
        if (
            receipt.response.turn_id is not None
            and receipt.response.turn_id != params.expected_turn_id
        ):
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Delivery key {key!r} was already accepted for turn "
                f"{receipt.response.turn_id}, not {params.expected_turn_id}",
            )
        self._receipts.move_to_end(key)
        self._touch_entry(_receipt_entry_id(receipt))
        return receipt.response.model_copy(
            update={
                "last_event_id": last_event_id,
                "delivery_id": params.delivery_id or receipt.response.delivery_id,
            }
        )

    def begin_steer(
        self, session_id: str, params: TurnSteerParams
    ) -> tuple[TurnSteerParams, bool, bool, bool]:
        """Bind a steer key to its canonical messageEntryId before runtime dispatch.

        Returns ``(canonical_params, newly_bound, newly_claimed, added_entry)``.
        """
        key = params.idempotency_key
        if (
            key is not None
            and (existing := self._ambiguous_steers.get(key)) is not None
        ):
            if existing.turn_id != params.expected_turn_id:
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT,
                    f"Delivery key {key!r} is pending for turn "
                    f"{existing.turn_id}, not {params.expected_turn_id}",
                )
            self._ambiguous_steers.move_to_end(key)
            self._touch_entry(existing.message_entry_id)
            canonical = params.model_copy(
                update={"client_user_message_id": existing.message_entry_id}
            )
            added = self.record_entry_delivery_id(
                existing.message_entry_id, params.delivery_id or existing.delivery_id
            )
            return canonical, False, False, added

        canonical = with_message_entry_id(session_id, params)
        entry_id = canonical.client_user_message_id
        newly_claimed = self.claim_entry(entry_id, key=key)
        added = self.record_entry_delivery_id(entry_id, canonical.delivery_id)
        if key is None or entry_id is None:
            return canonical, False, newly_claimed, added

        self._ambiguous_steers[key] = _AmbiguousSteer(
            turn_id=canonical.expected_turn_id,
            message_entry_id=entry_id,
            delivery_id=canonical.delivery_id,
        )
        self._ambiguous_steers.move_to_end(key)
        self._evict_ambiguous_steers(protect=key)
        return canonical, True, newly_claimed, added

    def release_ambiguous_steer(
        self,
        key: str | None,
        entry_id: str | None,
        *,
        newly_bound: bool,
        newly_claimed: bool,
        added_entry: bool,
    ) -> None:
        """Release steer state only for an attempt that never became ambiguous earlier."""
        if newly_bound and key is not None:
            self._ambiguous_steers.pop(key, None)
        if newly_claimed:
            self.release_entry_claim(entry_id)
        if added_entry:
            self.forget_entry_delivery_id(entry_id)

    def record_steer(self, key: str | None, response: TurnSteerResponse) -> None:
        self.record_entry_delivery_id(response.message_entry_id, response.delivery_id)
        self._touch_entry(response.message_entry_id)
        if key is not None:
            self._ambiguous_steers.pop(key, None)
            self._receipts[key] = _DeliveryReceipt("turn/steer", response)
            self._receipts.move_to_end(key)
            self._evict_receipts(protect=key)


def _delivered_steer_ids(
    entries: Sequence[tuple[str, bool, str | None]],
    *,
    turn_id: str,
    prev_input_id: str | None,
    end_input_id: str,
) -> list[str]:
    index_by_id = {entry_id: index for index, (entry_id, _, _) in enumerate(entries)}
    end_index = index_by_id.get(end_input_id)
    if end_index is None or not entries[end_index][1]:
        return []
    prev_index = index_by_id.get(prev_input_id) if prev_input_id is not None else None
    start_index = prev_index + 1 if prev_index is not None else 0
    return [
        entry_id
        for entry_id, is_steer, entry_turn_id in entries[start_index : end_index + 1]
        if is_steer and (entry_turn_id == turn_id or entry_id == end_input_id)
    ]


def _history_steer_tuples(
    current: PublicSessionState, raw_history: Sequence[Mapping[str, Any]] | None
) -> list[tuple[str, bool, str | None]]:
    if raw_history is not None:
        return [
            (
                entry_id,
                entry.get("type") == "message"
                and entry.get("role") == "user"
                and entry.get("source") == "turn_steer",
                entry.get("turnId") if isinstance(entry.get("turnId"), str) else None,
            )
            for entry in raw_history
            if isinstance(entry_id := entry.get("id"), str)
        ]
    return [
        (
            entry.id,
            isinstance(entry, PublicMessageEntry)
            and entry.role == "user"
            and entry.source == "turn_steer",
            entry.turn_id if isinstance(entry, PublicMessageEntry) else None,
        )
        for entry in (current.history or [])
    ]


def direct_turn_steered_events(
    previous: PublicSessionState,
    current: PublicSessionState,
    events: Sequence[AppServerEvent],
    entry_delivery_ids: Mapping[str, str],
    *,
    raw_history: Sequence[Mapping[str, Any]] | None = None,
) -> list[AppServerEvent]:
    """Emit TurnSteered events on the local direct path when steered input advances."""
    previous_turns = {turn.id: turn for turn in previous.turns or []}
    entries: list[tuple[str, bool, str | None]] | None = None
    steered_by_turn: dict[str, list[TurnSteered]] = {}
    for current_turn in current.turns or []:
        previous_turn = previous_turns.get(current_turn.id)
        if (
            previous_turn is None
            or previous_turn.status is not PublicTurnStatus.IN_PROGRESS
            or current_turn.input_entry_id is None
            or current_turn.input_entry_id == previous_turn.input_entry_id
        ):
            continue
        if entries is None:
            entries = _history_steer_tuples(current, raw_history)
        delivered_ids = _delivered_steer_ids(
            entries,
            turn_id=current_turn.id,
            prev_input_id=previous_turn.input_entry_id,
            end_input_id=current_turn.input_entry_id,
        )
        if delivered_ids:
            steered_by_turn[current_turn.id] = [
                TurnSteered(
                    session_id=current_turn.session_id,
                    turn_id=current_turn.id,
                    message_entry_id=entry_id,
                    delivery_id=entry_delivery_ids.get(entry_id),
                )
                for entry_id in delivered_ids
            ]

    if not steered_by_turn:
        return list(events)

    enriched: list[AppServerEvent] = []
    for event in events:
        if isinstance(event, TurnCompleted) and event.turn.id in steered_by_turn:
            enriched.extend(steered_by_turn.pop(event.turn.id))
        enriched.append(event)
    for remaining in steered_by_turn.values():
        enriched.extend(remaining)
    return enriched
