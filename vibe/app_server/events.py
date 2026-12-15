from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import compress, count
from operator import is_not
from typing import Any

from vibe.app_server._model import validate_wire
from vibe.app_server._patch import apply_json_patch, make_json_patch
from vibe.app_server.models import (
    JsonPatchOperation,
    PublicCallbackEntry,
    PublicChildSession,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicQueuedTurn,
    PublicSession,
    PublicSessionState,
    PublicTurn,
    PublicTurnQueue,
    PublicTurnStatus,
    validate_history_entry,
)
from vibe.app_server.protocol import (
    ArtifactCreatedParams,
    ArtifactDismissedParams,
    ArtifactUpdatedParams,
    ChildSessionUpdatedParams,
    ConnectorAuthRequiredParams,
    HistoryEntryAddedParams,
    HistoryEntryUpdatedParams,
    MCPAuthRequiredParams,
    Notification,
    PublicSessionArtifact,
    PublicSubscription,
    ServerErrorParams,
    ServerWarningParams,
    SessionCompactedParams,
    SessionContextClearedParams,
    SessionSnapshotParams,
    SessionUpdatedParams,
    StatsUpdatedParams,
    SubscriptionsUpdatedParams,
    TurnCompletedParams,
    TurnQueueUpdatedParams,
    TurnRetryingParams,
    TurnStartedParams,
    TurnSteeredParams,
)


@dataclass(frozen=True, slots=True)
class HistoryEntryAdded:
    entry: PublicHistoryEntry


@dataclass(frozen=True, slots=True)
class HistoryEntryUpdated:
    previous: PublicHistoryEntry
    entry: PublicHistoryEntry
    patch: list[JsonPatchOperation]


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    state: PublicSessionState


@dataclass(frozen=True, slots=True)
class SessionCompacted:
    params: SessionCompactedParams


@dataclass(frozen=True, slots=True)
class SessionContextCleared:
    params: SessionContextClearedParams


@dataclass(frozen=True, slots=True)
class SessionUpdated:
    previous: PublicSession
    session: PublicSession
    patch: list[JsonPatchOperation]


@dataclass(frozen=True, slots=True)
class TurnStarted:
    turn: PublicTurn


@dataclass(frozen=True, slots=True)
class TurnSteered:
    session_id: str
    turn_id: str
    message_entry_id: str
    delivery_id: str | None = None


@dataclass(frozen=True, slots=True)
class TurnCompleted:
    turn: PublicTurn


@dataclass(frozen=True, slots=True)
class TurnQueueUpdated:
    queue: PublicTurnQueue


@dataclass(frozen=True, slots=True)
class StatsUpdated:
    params: StatsUpdatedParams


@dataclass(frozen=True, slots=True)
class ChildSessionUpdated:
    child_session: PublicChildSession


@dataclass(frozen=True, slots=True)
class CallbackRequested:
    callback: PublicCallbackEntry


@dataclass(frozen=True, slots=True)
class TurnRetrying:
    params: TurnRetryingParams


@dataclass(frozen=True, slots=True)
class ServerWarning:
    params: ServerWarningParams


@dataclass(frozen=True, slots=True)
class ServerError:
    params: ServerErrorParams


@dataclass(frozen=True, slots=True)
class MCPAuthorizationRequiredEvent:
    params: MCPAuthRequiredParams


@dataclass(frozen=True, slots=True)
class ConnectorAuthorizationRequiredEvent:
    params: ConnectorAuthRequiredParams
    raw_connector_id: str | None = None
    action: str | None = None


@dataclass(frozen=True, slots=True)
class ArtifactCreated:
    """A session artifact (PR/MR) was detected and recorded."""

    artifact: PublicSessionArtifact


@dataclass(frozen=True, slots=True)
class ArtifactUpdated:
    """A session artifact changed (Phase 3+: markViewed, provider sync)."""

    artifact: PublicSessionArtifact


@dataclass(frozen=True, slots=True)
class ArtifactDismissed:
    artifact: PublicSessionArtifact


@dataclass(frozen=True, slots=True)
class SubscriptionsUpdated:
    """The session's subscriptions changed: one was turned on or off, paused,
    or delivered an event.
    """

    available: bool
    subscriptions: list[PublicSubscription]


type AppServerEvent = (
    HistoryEntryAdded
    | HistoryEntryUpdated
    | SessionSnapshot
    | SessionCompacted
    | SessionContextCleared
    | SessionUpdated
    | TurnStarted
    | TurnSteered
    | TurnCompleted
    | TurnQueueUpdated
    | StatsUpdated
    | ChildSessionUpdated
    | CallbackRequested
    | TurnRetrying
    | ServerWarning
    | ServerError
    | MCPAuthorizationRequiredEvent
    | ConnectorAuthorizationRequiredEvent
    | ArtifactCreated
    | ArtifactUpdated
    | ArtifactDismissed
    | SubscriptionsUpdated
)

_STREAMING_TEXT_PATHS = {"/content/0/text", "/text", "/state/outputText"}
# Session keys clients follow as a whole list: a change travels as one `replace`.
SESSION_WHOLE_KEYS = ("loops",)
# Keep retired IDs for as long as the server keeps retired enqueue retries.
_RETIRED_QUEUE_ITEM_HISTORY_SIZE = 256


def _merge_snapshot_suffix[ItemT](
    previous: list[ItemT] | None,
    current: list[ItemT] | None,
    *,
    item_id: Callable[[ItemT], str],
) -> tuple[list[ItemT] | None, bool]:
    if current is None:
        return previous, previous is not None
    if not previous or not current:
        return current, False

    first_current_id = item_id(current[0])
    overlap_start = next(
        (
            index
            for index, item in enumerate(previous)
            if item_id(item) == first_current_id
        ),
        None,
    )
    if overlap_start is None:
        return current, False

    overlap = previous[overlap_start:]
    if len(overlap) > len(current):
        return current, False
    if [item_id(item) for item in overlap] != [
        item_id(item) for item in current[: len(overlap)]
    ]:
        return current, False
    return [*previous[:overlap_start], *current], overlap_start > 0


def unchanged_prefix(before: Sequence[object], after: Sequence[object]) -> int:
    """How many leading items of ``after`` are the very objects ``before`` has there.

    An update keeps each entry it did not change as the same object, so a step
    that saw ``before`` can skip that prefix of ``after``. The comparison runs
    in C and never calls ``__eq__``: on a long Session, an update then costs
    what it changed, not the length of the history.
    """
    return next(
        compress(count(), map(is_not, before, after)), min(len(before), len(after))
    )


# The last dump of each in-progress entry, held next to the state it was taken
# from. A dump is reused only for that very object, so an entry replaced by
# another is dumped afresh; one mutated in place would not be.
type EntryDumps = dict[str, tuple[PublicHistoryEntry, dict[str, Any]]]


def _previous_dump(
    entry: PublicHistoryEntry, entry_dumps: EntryDumps | None
) -> dict[str, Any]:
    cached = entry_dumps.get(entry.id) if entry_dumps is not None else None
    if cached is not None and cached[0] is entry:
        return cached[1]
    return entry.model_dump(mode="json", by_alias=True)


def _current_dump(
    entry: PublicHistoryEntry, entry_dumps: EntryDumps | None
) -> dict[str, Any]:
    dumped = entry.model_dump(mode="json", by_alias=True)
    if entry_dumps is None:
        return dumped
    if entry.generation_status is PublicEntryGenerationStatus.IN_PROGRESS:
        entry_dumps[entry.id] = (entry, dumped)
    else:
        entry_dumps.pop(entry.id, None)
    return dumped


def _forget_dropped_dumps(
    entry_dumps: EntryDumps | None, history: list[PublicHistoryEntry], start: int
) -> None:
    if not entry_dumps:
        return
    missing = entry_dumps.keys() - {entry.id for entry in history[start:]}
    if missing:
        missing -= {entry.id for entry in history[:start]}
    for entry_id in missing:
        del entry_dumps[entry_id]


def reconcile_snapshot(
    previous: PublicSessionState,
    current: PublicSessionState,
    *,
    entry_dumps: EntryDumps | None = None,
) -> list[AppServerEvent]:
    events: list[AppServerEvent] = [SessionSnapshot(current)]
    if previous.session != current.session:
        events.append(
            SessionUpdated(
                previous=previous.session,
                session=current.session,
                patch=make_json_patch(
                    previous.session.model_dump(mode="json", by_alias=True),
                    current.session.model_dump(mode="json", by_alias=True),
                    whole_keys=SESSION_WHOLE_KEYS,
                ),
            )
        )

    previous_history = previous.history or []
    current_history = current.history or []
    # The shared prefix holds the same objects in both states: nothing changed.
    start = unchanged_prefix(previous_history, current_history)
    previous_entries = {entry.id: entry for entry in previous_history[start:]}
    for entry in current_history[start:]:
        prior = previous_entries.get(entry.id)
        if prior is None:
            events.append(HistoryEntryAdded(entry))
            continue
        if prior is entry or prior == entry:
            continue
        events.append(
            HistoryEntryUpdated(
                previous=prior,
                entry=entry,
                patch=make_json_patch(
                    _previous_dump(prior, entry_dumps),
                    _current_dump(entry, entry_dumps),
                    append_paths=_STREAMING_TEXT_PATHS,
                ),
            )
        )

    _forget_dropped_dumps(entry_dumps, current_history, start)

    previous_turns = {turn.id: turn for turn in previous.turns or []}
    for current_turn in current.turns or []:
        previous_turn = previous_turns.get(current_turn.id)
        if current_turn == previous_turn:
            continue
        if current_turn.status is PublicTurnStatus.IN_PROGRESS:
            events.append(TurnStarted(current_turn))
        else:
            events.append(TurnCompleted(current_turn))
    if previous.turn_queue != current.turn_queue:
        events.append(TurnQueueUpdated(current.turn_queue))
    previous_children = {child.id: child for child in previous.child_sessions}
    events.extend(
        ChildSessionUpdated(child)
        for child in current.child_sessions
        if previous_children.get(child.id) != child
    )
    return events


type _KnownEventParams = (
    HistoryEntryAddedParams
    | HistoryEntryUpdatedParams
    | SessionSnapshotParams
    | SessionCompactedParams
    | SessionContextClearedParams
    | SessionUpdatedParams
    | ChildSessionUpdatedParams
    | StatsUpdatedParams
    | TurnCompletedParams
    | TurnQueueUpdatedParams
    | TurnStartedParams
    | TurnSteeredParams
    | ArtifactCreatedParams
    | ArtifactUpdatedParams
    | ArtifactDismissedParams
    | SubscriptionsUpdatedParams
)


class EventSequenceError(RuntimeError):
    pass


class UnknownNotificationError(RuntimeError):
    pass


def parse_server_event(
    notification: Notification,
) -> (
    ServerWarning
    | ServerError
    | TurnRetrying
    | MCPAuthorizationRequiredEvent
    | ConnectorAuthorizationRequiredEvent
    | None
):
    match notification.method:
        case "warning":
            event = ServerWarning(
                validate_wire(ServerWarningParams, notification.params)
            )
        case "error":
            event = ServerError(validate_wire(ServerErrorParams, notification.params))
        case "turn/retrying":
            event = TurnRetrying(validate_wire(TurnRetryingParams, notification.params))
        case "mcp_catalog/authRequired":
            event = MCPAuthorizationRequiredEvent(
                validate_wire(MCPAuthRequiredParams, notification.params)
            )
        case "connector_catalog/authRequired":
            event = ConnectorAuthorizationRequiredEvent(
                validate_wire(ConnectorAuthRequiredParams, notification.params)
            )
        case _:
            event = None
    return event


class ClientProjection:
    def __init__(self, state: PublicSessionState) -> None:
        self.state = state
        self._entries = {entry.id: entry for entry in state.history or []}
        self._last_event_id = state.event_id
        self._generation = 0
        self._retired_queue_item_ids: OrderedDict[str, None] = OrderedDict()
        self._remember_started_queue_items(state)

    @property
    def history(self) -> list[PublicHistoryEntry]:
        return self.state.history or []

    @property
    def last_event_id(self) -> int:
        return self._last_event_id

    @property
    def generation(self) -> int:
        """How many times the whole state has been swapped out for another.

        Event IDs count what the server has published, so a state a request
        answered with carries the same watermark as the state it replaced.
        This counts the replacements themselves, which is what tells a caller
        holding a state that it is reading the conversation it started on.
        """
        return self._generation

    @property
    def history_before_cursor(self) -> str | None:
        return self.state.history_before_cursor

    def replace_state(self, state: PublicSessionState) -> None:
        self._replace_state(state)

    def prepend_history_page(self, entries: list[PublicHistoryEntry]) -> None:
        page_entries: list[PublicHistoryEntry] = []
        page_ids: set[str] = set()
        for entry in entries:
            if entry.id in page_ids:
                raise ValueError(f"Duplicate paged history entry: {entry.id}")
            page_ids.add(entry.id)
            if existing := self._entries.get(entry.id):
                if existing != entry:
                    raise ValueError(f"Conflicting paged history entry: {entry.id}")
                continue
            page_entries.append(entry)
        for entry in page_entries:
            self._entries[entry.id] = entry
        if self.state.history is None:
            self.state.history = []
        self.state.history[:0] = page_entries

    def ensure_callback(self, callback: PublicCallbackEntry) -> bool:
        if callback.id in self._entries:
            return False
        self._add_entry(callback)
        return True

    def adopt_turn_queue(
        self, queue: PublicTurnQueue, *, after_event_id: int
    ) -> PublicTurnQueue:
        """Adopt a queue read unless a newer event was already reduced."""
        if self._last_event_id > after_event_id:
            return self.state.turn_queue
        self._replace_turn_queue(queue)
        return queue

    def track_queued_turn(
        self, queued_turn: PublicQueuedTurn, *, session_id: str
    ) -> None:
        """Reconcile an enqueue result unless that queue item already retired."""
        if session_id != self.state.session.id:
            return
        if any(item.id == queued_turn.id for item in self.state.turn_queue.items):
            return
        if queued_turn.id in self._retired_queue_item_ids:
            return
        if any(turn.queue_item_id == queued_turn.id for turn in self.state.turns or []):
            self._remember_retired_queue_item(queued_turn.id)
            return
        self.state.turn_queue.items.append(queued_turn)

    def replace_queued_turn(self, queued_turn: PublicQueuedTurn) -> None:
        """Optimistically update an existing queued item without resurrecting it."""
        for index, item in enumerate(self.state.turn_queue.items):
            if item.id == queued_turn.id:
                self.state.turn_queue.items[index] = queued_turn
                return

    def begin_turn(self, turn: PublicTurn) -> None:
        if turn.session_id != self.state.session.id:
            raise EventSequenceError(
                f"Turn belongs to session {turn.session_id!r}, "
                f"expected {self.state.session.id!r}"
            )
        # The turn/start response can land after notifications already moved
        # this turn on (e.g. to interrupted); never roll it back to its start.
        if any(existing.id == turn.id for existing in self.state.turns or []):
            return
        self._replace_turn(turn)

    def consume(self, notification: Notification) -> AppServerEvent | None:
        params = _parse_event_params(notification)
        if isinstance(params, SessionCompactedParams | SessionContextClearedParams):
            self._validate_handoff(params)
            self._replace_state(params.state)
            if isinstance(params, SessionCompactedParams):
                return SessionCompacted(params)
            return SessionContextCleared(params)
        if isinstance(params, SessionSnapshotParams):
            self._validate_snapshot(params)
        if (
            isinstance(
                params,
                ArtifactCreatedParams | ArtifactUpdatedParams | ArtifactDismissedParams,
            )
            and params.event_id == 0
            and params.session_id == self.state.session.id
        ):
            # Sent off the session's stream, unnumbered: it carries no state.
            return self._apply_event(params)
        event_id = self._next_event_id(params.event_id, params.session_id)
        if event_id is None:
            return None
        event = self._apply_event(params)
        self._last_event_id = event_id
        return event

    def _apply_event(self, params: _KnownEventParams) -> AppServerEvent | None:
        event: AppServerEvent | None
        match params:
            case SessionSnapshotParams():
                self._apply_snapshot(params.state)
                event = SessionSnapshot(self.state)
            case SessionUpdatedParams():
                event = self._update_session(params)
            case HistoryEntryAddedParams():
                self._add_entry(params.entry)
                event = HistoryEntryAdded(params.entry)
            case HistoryEntryUpdatedParams():
                event = self._update_entry(params)
            case TurnStartedParams():
                self._replace_turn(params.turn)
                event = TurnStarted(params.turn)
            case TurnSteeredParams():
                event = TurnSteered(
                    session_id=params.session_id,
                    turn_id=params.turn_id,
                    message_entry_id=params.message_entry_id,
                    delivery_id=params.delivery_id,
                )
            case TurnCompletedParams():
                self._replace_turn(params.turn)
                event = TurnCompleted(params.turn)
            case TurnQueueUpdatedParams():
                self._replace_turn_queue(params.queue)
                event = TurnQueueUpdated(params.queue)
            case StatsUpdatedParams():
                self.state.session.token_usage = params.stats.token_usage
                event = StatsUpdated(params)
            case ChildSessionUpdatedParams():
                self._replace_child_session(params.child_session)
                event = ChildSessionUpdated(params.child_session)
            case ArtifactCreatedParams():
                # Artifacts live outside the projected session state; the
                # notification is forwarded as-is.
                event = ArtifactCreated(params.artifact)
            case ArtifactUpdatedParams():
                event = ArtifactUpdated(params.artifact)
            case ArtifactDismissedParams():
                event = ArtifactDismissed(params.artifact)
            case SubscriptionsUpdatedParams():
                event = SubscriptionsUpdated(params.available, params.subscriptions)
            case SessionCompactedParams() | SessionContextClearedParams():
                raise AssertionError("Session handoffs are reduced before events")
        return event

    def _next_event_id(self, event_id: object, session_id: object) -> int | None:
        if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id <= 0:
            raise EventSequenceError("App-server event IDs must be positive integers")
        if session_id != self.state.session.id:
            raise EventSequenceError(
                f"App-server event belongs to session {session_id!r}, "
                f"expected {self.state.session.id!r}"
            )
        if event_id <= self._last_event_id:
            return None
        expected = self._last_event_id + 1
        if event_id != expected:
            raise EventSequenceError(
                f"App-server event gap: expected {expected}, received {event_id}"
            )
        return event_id

    def _validate_snapshot(self, params: SessionSnapshotParams) -> None:
        if params.state.session.id != params.session_id:
            raise EventSequenceError(
                "App-server snapshot session does not match its notification"
            )
        if params.state.event_id != params.event_id:
            raise EventSequenceError(
                "App-server snapshot watermark does not match its notification"
            )

    def _validate_handoff(
        self, params: SessionCompactedParams | SessionContextClearedParams
    ) -> None:
        if params.old_session_id != self.state.session.id:
            raise EventSequenceError(
                "App-server handoff does not replace the active session"
            )
        if params.session_id == params.old_session_id:
            raise EventSequenceError("App-server handoff did not change session")
        if params.state.session.id != params.session_id:
            raise EventSequenceError(
                "App-server handoff state does not match its notification"
            )
        if params.state.event_id != params.event_id:
            raise EventSequenceError(
                "App-server handoff watermark does not match its notification"
            )
        if params.event_id <= 0:
            raise EventSequenceError("App-server handoff watermark must be positive")

    def _replace_state(self, state: PublicSessionState) -> None:
        if state.session.id == self.state.session.id:
            self._remember_removed_queue_items(self.state.turn_queue, state.turn_queue)
        else:
            self._retired_queue_item_ids.clear()
        self.state = state
        self._entries = {entry.id: entry for entry in state.history or []}
        self._last_event_id = state.event_id
        self._generation += 1
        self._remember_started_queue_items(state)

    def _apply_snapshot(self, state: PublicSessionState) -> None:
        previous = self.state
        if state.session.id != previous.session.id:
            self._replace_state(state)
            return

        # History and turns are append-only within one session. Live snapshots
        # carry only their latest page, so retain a contiguous page already loaded
        # before that suffix while taking updated entries from the snapshot.
        history, preserved_history_prefix = _merge_snapshot_suffix(
            previous.history, state.history, item_id=lambda entry: entry.id
        )
        turns, _ = _merge_snapshot_suffix(
            previous.turns, state.turns, item_id=lambda turn: turn.id
        )
        self._replace_state(
            state.model_copy(
                update={
                    "history": history,
                    "history_before_cursor": (
                        previous.history_before_cursor
                        if preserved_history_prefix
                        else state.history_before_cursor
                    ),
                    "turns": turns,
                }
            )
        )

    def _add_entry(self, entry: PublicHistoryEntry) -> None:
        if entry.id in self._entries:
            raise ValueError(f"Duplicate public history entry: {entry.id}")
        self._entries[entry.id] = entry
        if self.state.history is None:
            self.state.history = []
        self.state.history.append(entry)
        if (
            isinstance(entry, PublicCallbackEntry)
            and entry.state.status == "open"
            and all(
                callback.callback_id != entry.callback_id
                for callback in self.state.active_callbacks
            )
        ):
            self.state.active_callbacks.append(entry)

    def _update_entry(
        self, params: HistoryEntryUpdatedParams
    ) -> HistoryEntryUpdated | None:
        previous = self._entries.get(params.entry_id)
        if previous is None:
            return None
        if previous.generation_status is PublicEntryGenerationStatus.COMPLETED:
            raise ValueError(
                f"Completed public history entry is frozen: {params.entry_id}"
            )
        raw = previous.model_dump(mode="json", by_alias=True)
        entry = validate_history_entry(apply_json_patch(raw, params.patch))
        self._replace_entry(entry)
        if isinstance(entry, PublicCallbackEntry):
            self.state.active_callbacks = [
                callback
                for callback in self.state.active_callbacks
                if callback.callback_id != entry.callback_id
            ]
            if entry.state.status == "open":
                self.state.active_callbacks.append(entry)
        return HistoryEntryUpdated(previous=previous, entry=entry, patch=params.patch)

    def _replace_entry(self, entry: PublicHistoryEntry) -> None:
        self._entries[entry.id] = entry
        history = self.state.history
        if history is None:
            return
        for index, existing in enumerate(history):
            if existing.id == entry.id:
                history[index] = entry
                return

    def _replace_turn(self, turn: PublicTurn) -> None:
        if turn.queue_item_id is not None:
            self._remember_retired_queue_item(turn.queue_item_id)
        turns = self.state.turns
        if turns is None:
            self.state.turns = [turn]
            return
        for index, existing in enumerate(turns):
            if existing.id == turn.id:
                turns[index] = turn
                return
        turns.append(turn)

    def _replace_turn_queue(self, queue: PublicTurnQueue) -> None:
        self._remember_removed_queue_items(self.state.turn_queue, queue)
        self.state.turn_queue = queue

    def _replace_child_session(self, child_session: PublicChildSession) -> None:
        for index, existing in enumerate(self.state.child_sessions):
            if existing.id == child_session.id:
                self.state.child_sessions[index] = child_session
                return
        self.state.child_sessions.append(child_session)
        self.state.child_sessions.sort(key=lambda child: (child.created_at, child.id))

    def _remember_removed_queue_items(
        self, previous: PublicTurnQueue, current: PublicTurnQueue
    ) -> None:
        current_ids = {item.id for item in current.items}
        for item in previous.items:
            if item.id not in current_ids:
                self._remember_retired_queue_item(item.id)

    def _remember_started_queue_items(self, state: PublicSessionState) -> None:
        for turn in state.turns or []:
            if turn.queue_item_id is not None:
                self._remember_retired_queue_item(turn.queue_item_id)

    def _remember_retired_queue_item(self, queue_item_id: str) -> None:
        self._retired_queue_item_ids[queue_item_id] = None
        self._retired_queue_item_ids.move_to_end(queue_item_id)
        while len(self._retired_queue_item_ids) > _RETIRED_QUEUE_ITEM_HISTORY_SIZE:
            self._retired_queue_item_ids.popitem(last=False)

    def _update_session(self, params: SessionUpdatedParams) -> SessionUpdated:
        previous = self.state.session
        raw = previous.model_dump(mode="json", by_alias=True)
        patched = apply_json_patch(raw, params.patch)
        session = PublicSession.model_validate(patched)
        self.state.session = session
        return SessionUpdated(previous=previous, session=session, patch=params.patch)


_EVENT_PARAM_MODELS: dict[str, type[_KnownEventParams]] = {
    "session/snapshot": SessionSnapshotParams,
    "session/compacted": SessionCompactedParams,
    "session/contextCleared": SessionContextClearedParams,
    "session/updated": SessionUpdatedParams,
    "history/entryAdded": HistoryEntryAddedParams,
    "history/entryUpdated": HistoryEntryUpdatedParams,
    "turn/started": TurnStartedParams,
    "turn/steered": TurnSteeredParams,
    "turn/completed": TurnCompletedParams,
    "turn/queueUpdated": TurnQueueUpdatedParams,
    "session/statsUpdated": StatsUpdatedParams,
    "session/childSessionUpdated": ChildSessionUpdatedParams,
    "artifacts/created": ArtifactCreatedParams,
    "artifacts/updated": ArtifactUpdatedParams,
    "artifacts/dismissed": ArtifactDismissedParams,
    "subscriptions/updated": SubscriptionsUpdatedParams,
}


def _parse_event_params(notification: Notification) -> _KnownEventParams:
    model = _EVENT_PARAM_MODELS.get(notification.method)
    if model is None:
        raise UnknownNotificationError(
            f"Unknown app-server notification: {notification.method}"
        )
    return validate_wire(model, notification.params)
