from __future__ import annotations

from collections.abc import Callable, Sequence
import logging
from time import time_ns
from typing import NamedTuple, Protocol

from mistralai_vibe_local_harness import protocol as proto
from mistralai_vibe_local_harness.vibe._storage import ApprovalDecisionV1

logger = logging.getLogger(__name__)
_sink_error_warned = False
_JSON_ARGS = proto.RustJsonToolArguments
_TOOL_ACTION = (
    proto.RustRuntimeBuiltinToolCallAction,
    proto.RustProvidedToolCallAction,
)
_TOOL_EVENT = (proto.RustToolSucceededEvent, proto.RustToolFailedEvent)
_TURN_END = (
    proto.RustTurnCompletedObservation,
    proto.RustTurnFailedObservation,
    proto.RustTurnInterruptedObservation,
)
_ERR_EVENTS = (
    proto.RustToolFailureResult,
    proto.RustFailTurnEvent,
    proto.RustTurnFailedObservation,
)


class SpanHeader(NamedTuple):
    session_id: str
    turn_id: str | None
    parent_session_id: str | None
    started_at_ns: int
    ended_at_ns: int
    error: tuple[str, str] | None = None


class TurnSpan(NamedTuple):
    head: SpanHeader
    output_content: tuple[proto.RustContentBlock, ...] = ()
    stop_reason: str | None = None


class ModelSpan(NamedTuple):
    head: SpanHeader
    action_id: str
    purpose: str
    model: str
    provider: str
    messages: tuple[proto.RustMessage, ...] = ()
    temperature: float | None = None
    max_tokens: int | None = None
    result: proto.RustCompletionResult | None = None


class ToolSpan(NamedTuple):
    head: SpanHeader
    call_id: str
    tool_name: str
    is_provided: bool
    arguments: object
    result: proto.RustToolResult | None = None
    approval: ApprovalDecisionV1 | None = None
    """What the local gate decided for the call; none for a call Core ran."""


type LocalGenAISpanEvent = TurnSpan | ModelSpan | ToolSpan


class LocalGenAISpanSink(Protocol):
    @property
    def enabled(self) -> bool: ...

    def __call__(self, event: LocalGenAISpanEvent, /) -> None: ...


def active_genai_sink(sink: LocalGenAISpanSink | None) -> LocalGenAISpanSink | None:
    return sink if sink is not None and sink.enabled else None


def emit_genai_span(sink: LocalGenAISpanSink, event: LocalGenAISpanEvent) -> None:
    global _sink_error_warned
    try:
        sink(event)
    except Exception:
        if not _sink_error_warned:
            _sink_error_warned = True
            logger.warning(
                "GenAI span sink failed; further failures will be logged at debug",
                exc_info=True,
            )
        else:
            logger.debug("GenAI span sink failed", exc_info=True)


class LocalSpanTracker:
    def __init__(
        self,
        session_id: str,
        parent_id: str | None,
        sink: Callable[[], LocalGenAISpanSink | None],
    ) -> None:
        self._session, self._parent, self._sink = session_id, parent_id, sink
        self._turns: dict[str, int] = {}
        self._calls: dict[str, dict[str, tuple[str, object]]] = {}
        self._core: dict[str, dict[str, int]] = {}

    def _head(
        self, turn_id: str, start_ns: int, end_ns: int, src: object
    ) -> SpanHeader:
        err = src.error if isinstance(src, _ERR_EVENTS) else None
        pair = (err.code, err.message) if err is not None else None
        return SpanHeader(self._session, turn_id, self._parent, start_ns, end_ns, pair)

    def tool_start(self, action: proto.RustAction) -> int | None:
        sink = active_genai_sink(self._sink())
        return time_ns() if sink and isinstance(action, _TOOL_ACTION) else None

    def tool_end(
        self,
        action: proto.RustAction,
        start_ns: int | None,
        event: proto.RustEvent | None,
        approval: ApprovalDecisionV1 | None = None,
    ) -> None:
        sink = active_genai_sink(self._sink())
        if start_ns is None or sink is None or not isinstance(action, _TOOL_ACTION):
            return
        if isinstance(action, proto.RustProvidedToolCallAction):
            provided, name = True, f"{action.call.group_name}.{action.call.tool_name}"
        else:
            provided, name = False, action.call.name
        result = event.result if isinstance(event, _TOOL_EVENT) else None
        err_src = result if isinstance(result, proto.RustToolFailureResult) else event
        head = self._head(action.turn_id, start_ns, time_ns(), err_src)
        args = action.call.arguments
        emit_genai_span(
            sink, ToolSpan(head, action.call_id, name, provided, args, result, approval)
        )

    def observe(self, observations: Sequence[proto.RustObservation]) -> None:
        if (sink := active_genai_sink(self._sink())) is None:
            return
        for obs in observations:
            if isinstance(obs, proto.RustTurnStartedObservation):
                self._turns[obs.turn_id] = time_ns()
            elif isinstance(obs, proto.RustAssistantMessageCommittedObservation):
                calls = self._calls.setdefault(obs.turn_id, {})
                for part in obs.candidate.message.content:
                    if isinstance(part, proto.RustModelToolCallPart):
                        raw = part.arguments
                        val = raw.value if isinstance(raw, _JSON_ARGS) else raw.raw
                        calls[part.id] = (part.name, val)
            elif isinstance(obs, proto.RustToolExecutionStartedObservation):
                if obs.executed_by_core:
                    self._core.setdefault(obs.turn_id, {})[obs.call_id] = time_ns()
            elif isinstance(obs, proto.RustToolExecutionFinishedObservation):
                turn_id, call_id, res = obs.turn_id, obs.call_id, obs.result
                start_ns = self._core.get(turn_id, {}).pop(call_id, None)
                if start_ns is not None:
                    calls = self._calls.get(turn_id, {})
                    name, args = calls.pop(call_id, ("unknown", {}))
                    head = self._head(turn_id, start_ns, time_ns(), res)
                    span = ToolSpan(head, call_id, name, False, args, res)
                    emit_genai_span(sink, span)
            elif isinstance(obs, _TURN_END):
                turn_id, end_ns = obs.turn_id, time_ns()
                self._calls.pop(turn_id, None)
                self._core.pop(turn_id, None)
                start_ns = self._turns.pop(turn_id, end_ns)
                head = self._head(turn_id, start_ns, end_ns, obs)
                done = isinstance(obs, proto.RustTurnCompletedObservation)
                out, stop = (tuple(obs.output), obs.stop_reason) if done else ((), None)
                emit_genai_span(sink, TurnSpan(head, out, stop))
