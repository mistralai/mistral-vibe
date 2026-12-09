"""The model and tool facts of target runtime Sessions, as content-free records.

The target runtime runs in the app server's process, so it reports each model
attempt, tool outcome and automatic compaction through its in-process
observability interface
(``mistralai.vibe.harness.runtime.observability``), not the Session API. One
``TargetObservations`` serves a store's Session manager: as its sink, it turns
the events the app server needs into records and queues each on the
``TargetObservationQueue`` of its root Session, which the app server drains
on its own loop; as its observation context, it gives each model call the
Session and the allowlisted host context of the Turn, read at the call so it
follows a long-lived Session from Turn to Turn.

The runtime calls both synchronously and guards them: neither awaits, and an
error in either is logged and dropped, so recording never changes model or tool
work. A queue nobody drains keeps only its latest records. The app server
consumes each one in one place, the adapter's ``_drain_target_observations``.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Final, Literal

from mistralai.vibe.harness.runtime.completion.models import CompletionPurpose
from mistralai.vibe.harness.runtime.genai import ToolApprovalOutcome
from mistralai.vibe.harness.runtime.observability import (
    AgentOperationStarted,
    BuiltinFileMetricsObservation,
    CompletionAttemptOutcome,
    CompletionCallType,
    CompletionUsageObservation,
    ContextCompactionFinished,
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelOperationStarted,
    ObservabilityEvent,
    ObservationContext,
    ToolCategory,
    ToolOperationFailed,
    ToolOperationFinished,
)

from vibe.observability.logging import logger

HOST_CONTEXT_KEYS: Final = ("message_id",)
"""The host context keys a target Session's model calls and records carry.

``message_id`` is the client ID of the user message the Turn answers, as the
Session's attribution names it for its provider requests: the message of the
latest Turn start or steer sent, put back when the runtime refuses it. The
runtime also sends it, with ``session_id``, on Mistral provider requests, as the
local runtime does. Any other key the host context source returns is dropped,
and so is a value longer than the provider takes.
"""

_METADATA_VALUE_LIMIT: Final = 512
"""The longest metadata value the Mistral API takes; a longer one fails the call."""

_QUEUE_LIMIT: Final = 1_000
"""Records a queue keeps between two drains; older ones are dropped."""

_REMEMBERED_LIMIT: Final = 1_000
"""How many recent Turns and model attempts in progress the store remembers.

A tool outcome does not name its Session: its Turn gives it, and an outcome of
a Turn not learned yet waits for it. A model attempt's end does not repeat its
request sizes and reasoning setting: its start and provider calls give them."""

type HostContextSource = Callable[[], Mapping[str, str]]
"""The current host context of a root Session; read at each model call."""


@dataclass(frozen=True, slots=True)
class ModelAttemptRecord:
    """One model attempt of a target Session, as the runtime ended it.

    The request sizes, in characters and messages, are None when the attempt's
    start was not seen. ``reasoning_level`` is the reasoning setting its latest
    provider call sent, None when it sent none or no call started.
    """

    session_id: str
    turn_id: str | None
    action_id: str
    context: Mapping[str, str]
    model: str
    provider: str
    purpose: CompletionPurpose
    call_type: CompletionCallType
    outcome: CompletionAttemptOutcome
    duration_seconds: float
    time_to_first_token_seconds: float | None
    stop_reason: str
    usage: CompletionUsageObservation
    error_type: str | None
    context_characters: int | None
    context_messages: int | None
    prompt_characters: int | None
    reasoning_level: str | None


@dataclass(frozen=True, slots=True)
class ToolOutcomeRecord:
    """The final outcome of one tool call of a target Session.

    ``error_code`` is the failure's code, never its message.
    """

    session_id: str
    turn_id: str
    action_id: str
    call_id: str
    context: Mapping[str, str]
    tool_name: str
    category: ToolCategory
    outcome: Literal["completed", "failed", "cancelled"]
    error_code: str | None
    duration_seconds: float | None
    approval: ToolApprovalOutcome | None
    file_metrics: BuiltinFileMetricsObservation | None
    executed_by_core: bool


@dataclass(frozen=True, slots=True)
class CompactionRecord:
    """One automatic compaction of a target Session that ended inside a Turn.

    ``compaction_id`` names its history checkpoint, ``history:<compaction_id>``.
    ``reason`` is the Vibe CLI's ``compaction_failed`` reason of a rejected
    summary, None otherwise.
    """

    session_id: str
    turn_id: str
    compaction_id: str
    context: Mapping[str, str]
    succeeded: bool
    compaction_threshold: int
    reason: Literal["tool_call", "empty_summary"] | None


type TargetObservation = ModelAttemptRecord | ToolOutcomeRecord | CompactionRecord
type _TurnRecord = ToolOutcomeRecord | CompactionRecord
"""A record that names only its Turn: the Turn gives its Session and context."""


class TargetObservationQueue:
    """One root Session's records, its subagents' included, until drained.

    Same contract as the adapter's ``RequestSentQueue``, bounded: when nobody
    drains it, it keeps the latest ``limit`` records.
    """

    __slots__ = ("_limit", "_pending", "_warned")

    def __init__(self, limit: int = _QUEUE_LIMIT) -> None:
        self._limit = limit
        self._pending: deque[TargetObservation] = deque(maxlen=limit)
        self._warned = False

    def record(self, observation: TargetObservation) -> None:
        if len(self._pending) == self._limit and not self._warned:
            self._warned = True
            # Debug: the adapter drains it at each update of the Session.
            logger.debug(
                "Dropping the oldest target runtime observations: nobody drained %d",
                self._limit,
            )
        self._pending.append(observation)

    def drain(self) -> list[TargetObservation]:
        # Swap, as ``RequestSentQueue`` does, so a record made meanwhile is kept.
        pending = self._pending
        self._pending = deque(maxlen=self._limit)
        return list(pending)


@dataclass(frozen=True, slots=True)
class _Root:
    queue: TargetObservationQueue
    host_context: HostContextSource


@dataclass(frozen=True, slots=True)
class _Turn:
    session_id: str


@dataclass(slots=True)
class _Attempt:
    """What a model attempt's start and provider calls said, until it ends."""

    context_characters: int
    context_messages: int
    prompt_characters: int
    reasoning_level: str | None = None


class TargetObservations:
    """The observability sink and observation context of one Session manager."""

    def __init__(self, *, remembered_limit: int = _REMEMBERED_LIMIT) -> None:
        # Each root Session's opens, the one it records on last: a reopen may
        # fail, or shut down, while an earlier open stays.
        self._roots: dict[str, list[_Root]] = {}
        # Each subagent's root Session, whose queue gets its records.
        self._root_ids: dict[str, str] = {}
        self._turns: OrderedDict[str, _Turn] = OrderedDict()
        # Tool outcomes and compactions of Turns not learned yet: one a reopen
        # carries on.
        self._unplaced: OrderedDict[str, deque[_TurnRecord]] = OrderedDict()
        self._attempts: OrderedDict[str, _Attempt] = OrderedDict()
        self._remembered_limit = remembered_limit
        self._context_failed = False

    def follow(
        self,
        session_id: str,
        queue: TargetObservationQueue,
        host_context: HostContextSource,
    ) -> Callable[[], None]:
        """Queue the records of the root Session ``session_id`` on ``queue``.

        Returns what undoes it: ``forget`` of this ``queue``.
        """
        self._roots.setdefault(session_id, []).append(_Root(queue, host_context))

        def undo() -> None:
            self.forget(session_id, queue)

        return undo

    def adopt(self, session_id: str, root_session_id: str) -> None:
        """Queue a subagent's records on its root Session's queue."""
        if session_id != root_session_id:
            self._root_ids[session_id] = root_session_id

    def root_of(self, session_id: str) -> str:
        """The root Session of ``session_id``: itself, unless it is a subagent."""
        return self._root_ids.get(session_id, session_id)

    def forget(
        self, session_id: str, queue: TargetObservationQueue | None = None
    ) -> bool:
        """Stop recording a root Session and its subagents; whether it stopped.

        With ``queue``, only that open of it ends: another open of the Session
        keeps recording, and this returns False. When the open it recorded on
        ends first, a reopen that failed or shut down before it was used, the
        open below records again and gets what ``queue`` got meanwhile.
        """
        opens = self._roots.get(session_id)
        if opens is None:
            return True
        if queue is not None:
            index = next(
                (index for index, root in enumerate(opens) if root.queue is queue), None
            )
            if index is not None:
                ended = opens.pop(index)
                if opens and index == len(opens):
                    for record in ended.queue.drain():
                        opens[-1].queue.record(record)
            if opens:
                return False
        del self._roots[session_id]
        for child_id in [
            child for child, root in self._root_ids.items() if root == session_id
        ]:
            del self._root_ids[child_id]
        return True

    def remember_turn(self, session_id: str, turn_id: str) -> None:
        """Learn the Session of a Turn: one that starts, or one a reopened
        Session carries on or ended, which does not start again.

        A tool outcome names only its Turn.
        """
        if turn_id not in self._turns:
            self._learn_turn(turn_id, _Turn(session_id))

    def host_context_source(self, session_id: str) -> HostContextSource | None:
        """The host context source of the root Session's open it records on."""
        opens = self._roots.get(session_id)
        return opens[-1].host_context if opens else None

    def host_context_of(self, session_id: str) -> dict[str, str]:
        """The whole host context of the root Session's open it records on;
        empty for a subagent or a Session not open.
        """
        opens = self._roots.get(session_id)
        return dict(opens[-1].host_context()) if opens else {}

    def context(
        self, *, session_id: str, turn_id: str | None
    ) -> ObservationContext | None:
        """The context of one model call: ``CompletionObservationContexts``."""
        root = self._root(session_id)
        if root is None:
            return None
        if turn_id is not None:
            if turn_id in self._turns:
                self._turns.move_to_end(turn_id)
            else:
                self._learn_turn(turn_id, _Turn(session_id))
        context = self._host_context(root)
        return ObservationContext(attributes={"session_id": session_id, **context})

    def emit(self, event: ObservabilityEvent) -> None:
        """Record the events the app server needs: ``ObservabilitySink``.

        Only their content-free fields are read.
        """
        match event:
            case AgentOperationStarted():
                self.remember_turn(event.session_id, event.turn_id)
            case ModelAttemptStarted():
                _remember(
                    self._attempts,
                    event.action_id,
                    _Attempt(
                        event.context_characters,
                        event.context_messages,
                        event.prompt_characters,
                    ),
                    self._remembered_limit,
                )
            case ModelOperationStarted():
                if (attempt := self._attempts.get(event.action_id)) is not None:
                    attempt.reasoning_level = event.sampling.reasoning_level
            case ModelAttemptFinished():
                self._record_model_attempt(event)
            case ToolOperationFinished():
                # Content-free from here, also while it waits for its Turn.
                self._record_by_turn(event.turn_id, _tool_outcome(event))
            case ContextCompactionFinished():
                self._record_by_turn(event.turn_id, _compaction(event))
            case _:
                pass

    def _record_model_attempt(self, event: ModelAttemptFinished) -> None:
        attempt = self._attempts.pop(event.action_id, None)
        session_id = event.context.attributes.get("session_id")
        if session_id is None and event.turn_id is not None:
            turn = self._turns.get(event.turn_id)
            session_id = turn.session_id if turn is not None else None
        if session_id is None:
            return
        self._queue(
            session_id,
            ModelAttemptRecord(
                session_id=session_id,
                turn_id=event.turn_id,
                action_id=event.action_id,
                context=_allowed(event.context.attributes),
                model=event.model,
                provider=event.provider,
                purpose=event.purpose,
                call_type=event.call_type,
                outcome=event.outcome,
                duration_seconds=event.duration_seconds,
                time_to_first_token_seconds=event.time_to_first_token_seconds,
                stop_reason=event.stop_reason,
                usage=event.usage,
                error_type=event.error_type,
                context_characters=attempt.context_characters if attempt else None,
                context_messages=attempt.context_messages if attempt else None,
                prompt_characters=attempt.prompt_characters if attempt else None,
                reasoning_level=attempt.reasoning_level if attempt else None,
            ),
        )

    def _learn_turn(self, turn_id: str, turn: _Turn) -> None:
        _remember(self._turns, turn_id, turn, self._remembered_limit)
        for held in self._unplaced.pop(turn_id, ()):
            self._place(turn, held)

    def _record_by_turn(self, turn_id: str, record: _TurnRecord) -> None:
        turn = self._turns.get(turn_id)
        if turn is None:
            unplaced = self._unplaced.get(turn_id)
            if unplaced is None:
                unplaced = deque(maxlen=_QUEUE_LIMIT)
                _remember(self._unplaced, turn_id, unplaced, self._remembered_limit)
            unplaced.append(record)
            return
        self._place(turn, record)

    def _place(self, turn: _Turn, record: _TurnRecord) -> None:
        root = self._root(turn.session_id)
        if root is None:
            return
        root.queue.record(
            replace(
                record, session_id=turn.session_id, context=self._host_context(root)
            )
        )

    def _queue(self, session_id: str, record: TargetObservation) -> None:
        root = self._root(session_id)
        if root is not None:
            root.queue.record(record)

    def _root(self, session_id: str) -> _Root | None:
        opens = self._roots.get(self.root_of(session_id))
        return opens[-1] if opens else None

    def _host_context(self, root: _Root) -> dict[str, str]:
        try:
            return _allowed(root.host_context())
        except Exception as error:
            # The call goes on with its Session only. Its type alone is logged,
            # as the runtime logs a failing sink.
            log = logger.debug if self._context_failed else logger.warning
            self._context_failed = True
            log("Target observation host context failed: %s", type(error).__name__)
            return {}


def _tool_outcome(event: ToolOperationFinished) -> ToolOutcomeRecord:
    """The outcome's record, without its Session and context: its Turn gives them."""
    outcome = event.outcome
    return ToolOutcomeRecord(
        session_id="",
        turn_id=event.turn_id,
        action_id=event.action_id,
        call_id=event.call_id,
        context={},
        tool_name=event.tool_name,
        category=event.category,
        outcome=outcome.type,
        error_code=(
            outcome.result.error.code
            if isinstance(outcome, ToolOperationFailed)
            else None
        ),
        duration_seconds=event.duration_seconds,
        approval=event.approval,
        file_metrics=event.builtin_file_metrics,
        executed_by_core=event.executed_by_core,
    )


def _compaction(event: ContextCompactionFinished) -> CompactionRecord:
    """The compaction's record, without its Session and context: its Turn gives them."""
    return CompactionRecord(
        session_id="",
        turn_id=event.turn_id,
        compaction_id=event.compaction_id,
        context={},
        succeeded=event.outcome == "compacted",
        compaction_threshold=event.compaction_threshold,
        reason=event.reason,
    )


def _remember[T](
    remembered: OrderedDict[str, T], key: str, value: T, limit: int
) -> None:
    remembered[key] = value
    remembered.move_to_end(key)
    while len(remembered) > limit:
        remembered.popitem(last=False)


def _allowed(attributes: Mapping[str, object]) -> dict[str, str]:
    return {
        key: value
        for key in HOST_CONTEXT_KEYS
        if isinstance(value := attributes.get(key), str)
        and len(value) <= _METADATA_VALUE_LIMIT
    }


__all__ = [
    "HOST_CONTEXT_KEYS",
    "CompactionRecord",
    "ModelAttemptRecord",
    "TargetObservation",
    "TargetObservationQueue",
    "TargetObservations",
    "ToolOutcomeRecord",
]
