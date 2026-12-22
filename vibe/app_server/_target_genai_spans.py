"""The GenAI spans of target runtime Sessions, exported through ProcessOtel.

The target runtime builds the spans itself: a root Session's Turn is traced when
the Session manager's ``genai_trace_parents`` factory gives it a trace parent,
and the runtime's ``GenAITelemetrySink`` turns that Turn's events into one trace
of ``invoke_agent mistral-vibe``, ``chat <model>`` and ``execute_tool <tool>``
spans. A subagent's Turn joins the trace of the spawn that started it, and is
exported as its root Session is. ``TargetGenAISpans`` is both: it gives a Turn
its parent, and passes the runtime's events to a sink bound to the process's
isolated ``ProcessOtel`` facade.

The OTLP pipeline, destination, credentials, and redaction are owned for the
process lifetime by ``ProcessServices.otel`` (``ProcessOtel``). Each Turn is
gated per Session from its effective config (both ``enable_telemetry`` and
``enable_otel`` must be enabled, and external monitoring must not be disabled).
A Session whose effective ``otel_endpoint`` differs from the process
destination logs a warning once and continues exporting to the process
destination until restart. A Session whose effective ``otel_redaction`` differs
from the process redaction logs a warning once; export is skipped when the
Session requests stricter redaction than the process pipeline, and continues
under the process redaction when looser.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from mistralai.vibe.harness.runtime.genai import (
    AgentOperationFinished,
    AgentOperationStarted,
    GenAIAgentIdentity,
    GenAIRootTraceParent,
    HookOperationFinished,
    ModelOperationFinished,
    ModelOperationStarted,
    ToolOperationFinished,
)

from vibe.app_server._otel import ProcessOtel, SessionOtelGate
from vibe.core.tracing import VIBE_AGENT_NAME

if TYPE_CHECKING:
    from mistralai.observability.otel import Observability
    from mistralai.vibe.harness.app_server.session import AgentConfig
    from mistralai.vibe.harness.runtime.genai_telemetry_sink import GenAITelemetrySink
    from mistralai.vibe.harness.runtime.observability import ObservabilityEvent

    from vibe.core.config import VibeConfigSchema

type SessionConfigs = Callable[[str], VibeConfigSchema | None]
"""A root Session's current config, None for a Session the store no longer holds."""
type SessionRoots = Callable[[str], str]
"""The root Session of a Session: itself, unless it is a subagent."""


class TargetGenAISpans:
    """Trace a store's target Sessions' Turns with GenAI spans via ``ProcessOtel``.

    Call ``forget`` when a Session leaves the store. Pass ``trace_parent`` as
    the Session manager's ``genai_trace_parents`` and the object itself as one
    of its sinks.
    """

    def __init__(
        self,
        configs: SessionConfigs,
        roots: SessionRoots = lambda session: session,
        *,
        otel: ProcessOtel | None = None,
    ) -> None:
        self._configs = configs
        self._roots = roots
        self._otel = otel
        self._gate = SessionOtelGate(otel, "target")
        self._sink: GenAITelemetrySink | None = None
        self._sink_facade: Observability | None = None
        # Each subagent's root, kept until the root is dropped: a closing root
        # stops ``roots`` from knowing its subagents while their Turns still run.
        self._subagent_roots: dict[str, str] = {}
        # The Session of each model call whose span the sink opened, by
        # (action ID, attempt): its end carries the answer, but not the Session.
        self._model_calls: dict[tuple[str, int], str] = {}
        # Each Session's Turns the runtime started, or that emitted a span event,
        # while it exported, and whose agent span has not ended yet: a Turn the
        # runtime refuses does neither, and one a restarted process carries on
        # emits its own events.
        self._running: dict[str, set[str]] = {}
        # Sessions that left the store while such a Turn still ran, with the
        # config they last had: that Turn goes on, and so does its export.
        self._left: dict[str, VibeConfigSchema] = {}

    def forget(self, session_id: str) -> None:
        """The Session left the store; call it before its config goes.

        Closing a Session does not stop the Turn it runs: the Turns traced
        until then keep exporting, with the config it has now, until their
        agent spans end.
        """
        self._gate.forget(session_id)
        config = self._configs(session_id)
        if self._running.get(session_id) and config is not None:
            self._left[session_id] = config
            return
        self._drop(session_id)

    def _drop(self, session_id: str) -> None:
        for child, root in list(self._subagent_roots.items()):
            if root == session_id:
                del self._subagent_roots[child]
        self._left.pop(session_id, None)
        self._running.pop(session_id, None)
        self._gate.forget(session_id)
        # The Session's model calls whose end has not arrived: one that never
        # does would keep its span, and the prompt on it, for the process.
        for call, owner in list(self._model_calls.items()):
            if owner == session_id:
                del self._model_calls[call]
                self._discard_model_span(*call)

    def trace_parent(
        self, *, session_id: str, turn_id: str, agent_config: AgentConfig
    ) -> GenAIRootTraceParent | None:
        """The new Turn's trace parent, or None to leave it untraced."""
        del agent_config
        if self._configs(session_id) is not None:
            self._left.pop(session_id, None)
        config = self._config(session_id)
        if config is None or self._gate.resolve_facade(session_id, config) is None:
            return None
        return GenAIRootTraceParent.for_turn(
            enabled=True,
            traceparent=None,
            tracestate=None,
            conversation_id=None,
            session_id=session_id,
            turn_id=turn_id,
            agent=GenAIAgentIdentity.of(name=VIBE_AGENT_NAME, id=None),
        )

    def emit(self, event: ObservabilityEvent) -> None:
        if isinstance(event, AgentOperationStarted):
            # The runtime accepted the Turn; the sink starts no span for it.
            root = self._root_of(event.session_id)
            if self._exporting(root):
                self._running.setdefault(root, set()).add(event.turn_id)
            return
        if isinstance(event, AgentOperationFinished):
            self._emit_agent_end(event)
            return
        if isinstance(event, ModelOperationFinished):
            session_id = self._model_calls.pop((event.action_id, event.attempt), None)
            if session_id is not None:
                if (
                    self._exporting(session_id)
                    and (sink := self._get_sink()) is not None
                ):
                    sink.emit(event)
                else:
                    self._discard_model_span(event.action_id, event.attempt)
            return
        session_id = _session_of(event)
        if session_id is None:
            return
        session_id = self._root_of(session_id)
        if not self._exporting(session_id) or (sink := self._get_sink()) is None:
            return
        if (turn_id := _turn_of(event)) is not None:
            self._running.setdefault(session_id, set()).add(turn_id)
        if isinstance(event, ModelOperationStarted):
            self._model_calls[event.action_id, event.attempt] = session_id
        # Events of untraced Turns carry no parent: the sink drops them.
        sink.emit(event)

    def _emit_agent_end(self, event: AgentOperationFinished) -> None:
        """Export the Turn's agent span if its Session still exports, then
        drop a Session that left once its last traced Turn ends.
        """
        session_id = self._root_of(event.session_id)
        if self._exporting(session_id) and (sink := self._get_sink()) is not None:
            sink.emit(event)
        running = self._running.get(session_id)
        if running is not None:
            running.discard(event.turn_id)
            if not running and session_id in self._left:
                if self._configs(session_id) is None:
                    self._drop(session_id)
                else:
                    self._left.pop(session_id, None)

    def _get_sink(self) -> GenAITelemetrySink | None:
        if self._otel is None:
            return None
        facade = self._otel.facade
        if facade is None:
            return None
        if self._sink is None or self._sink_facade is not facade:
            from mistralai.vibe.harness.runtime.genai_telemetry_sink import (
                GenAITelemetrySink,
            )

            self._sink = GenAITelemetrySink(include_content=True, telemetry=facade)
            self._sink_facade = facade
        return self._sink

    def _discard_model_span(self, action_id: str, attempt: int) -> None:
        """Drop the ``chat`` span the sink opened for the model call, unsent.

        The sink keeps each started model call, with its prompt, until its end
        arrives, and ending one sends it. It has no public way to drop one, so
        this removes its entry: a span never ended is never exported, and
        nothing else holds it.
        """
        if self._sink is not None:
            self._sink._model_spans.pop(f"model:{action_id}:{attempt}", None)

    def _root_of(self, session_id: str) -> str:
        """The root Session of ``session_id``, also once the root closed."""
        root = self._roots(session_id)
        if root != session_id:
            self._subagent_roots[session_id] = root
            return root
        return self._subagent_roots.get(session_id, session_id)

    def _config(self, session_id: str) -> VibeConfigSchema | None:
        """The Session's current config, or the last one if it left the store."""
        config = self._configs(session_id)
        return config if config is not None else self._left.get(session_id)

    def _exporting(self, session_id: str) -> bool:
        """Whether the Session's spans may leave now."""
        config = self._config(session_id)
        return config is not None and self._gate.can_export(config)


def _session_of(event: ObservabilityEvent) -> str | None:
    """The Session of a GenAI span event, a root or a subagent; None for events
    that start no span. A span's conversation is its Session.
    """
    match event:
        case AgentOperationFinished():
            return event.session_id
        case ModelOperationStarted():
            return None if event.parent is None else event.parent.conversation_id
        case ToolOperationFinished() | HookOperationFinished():
            operation = event.operation
            return None if operation is None else operation.parent.conversation_id
        case _:
            return None


def _turn_of(event: ObservabilityEvent) -> str | None:
    """The Turn of a span event ``_session_of`` names a Session for."""
    match event:
        case (
            ModelOperationStarted() | ToolOperationFinished() | HookOperationFinished()
        ):
            return event.turn_id
        case _:
            return None


def _enabled(config: VibeConfigSchema) -> bool:
    return SessionOtelGate.session_enabled(config)


__all__ = ["TargetGenAISpans"]
