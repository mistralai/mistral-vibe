"""The GenAI spans of target runtime Sessions, exported when the user turns them on.

The target runtime builds the spans itself: a root Session's Turn is traced when
the Session manager's ``genai_trace_parents`` factory gives it a trace parent,
and the runtime's ``GenAITelemetrySink`` turns that Turn's events into one trace
of ``invoke_agent mistral-vibe``, ``chat <model>`` and ``execute_tool <tool>``
spans. A subagent's Turn joins the trace of the spawn that started it, and is
exported as its root Session is. ``TargetGenAISpans`` is both: it gives a Turn its parent, and passes the
runtime's events to the sink.

The spans carry prompts, outputs, tool arguments and results, so they leave only
through the destination the Session's own config names: ``otel_endpoint``, or
Mistral's telemetry endpoint with the user's credentials, redacted per
``otel_redaction`` (``vibe.core.tracing``). The Observability SDK holds one
pipeline per process, so the first Session opened with both ``enable_telemetry``
and ``enable_otel`` on sets its destination until the process ends; a Session
whose destination differs is not traced, with a warning. A Session's destination
is read when it opens, off the event loop because the credential may come from
the keychain. A Turn is traced only while the Session's config still has both
settings on and the same destination settings.

The pipeline owns its OpenTelemetry providers and installs no global one, so
nothing else in the process starts exporting. Spans go out from a background
thread: a failing or slow exporter drops spans, never delays a Session, and
closing a store waits a few seconds at most for the spans still queued.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import threading
import time
from typing import TYPE_CHECKING, Final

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

from vibe import __version__
from vibe.core.config import OtelRedactionMode, OtelSpanExporterConfig
from vibe.core.config._external_monitoring import is_external_monitoring_disabled
from vibe.core.tracing import (
    VIBE_AGENT_NAME,
    build_otel_span_exporter_config,
    build_span_exporter,
)
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from mistralai.vibe.harness.app_server.session import AgentConfig
    from mistralai.vibe.harness.runtime.genai_telemetry_sink import GenAITelemetrySink
    from mistralai.vibe.harness.runtime.observability import ObservabilityEvent

    from vibe.core.config import VibeConfigSchema

type SessionConfigs = Callable[[str], VibeConfigSchema | None]
"""A root Session's current config, None for a Session the store no longer holds."""
type SessionRoots = Callable[[str], str]
"""The root Session of a Session: itself, unless it is a subagent."""

_FLUSH_TIMEOUT_SECONDS: Final = 5.0
"""How long closing stores waits for the spans still queued to leave."""


@dataclass(frozen=True, slots=True)
class _Destination:
    """Where a Session's spans go, as its config named it when it opened."""

    exporter: OtelSpanExporterConfig
    redaction: OtelRedactionMode
    # The config values ``exporter`` was derived from, compared at each Turn.
    settings: tuple[object, ...]


class TargetGenAISpans:
    """Trace a store's target Sessions' Turns with GenAI spans when their config asks.

    Call ``open`` when a Session opens and ``forget`` when it leaves the store.
    Pass ``trace_parent`` as the Session manager's ``genai_trace_parents`` and
    the object itself as one of its sinks.
    """

    def __init__(
        self, configs: SessionConfigs, roots: SessionRoots = lambda session: session
    ) -> None:
        self._configs = configs
        self._roots = roots
        # Each subagent's root, kept until the root is dropped: a closing root
        # stops ``roots`` from knowing its subagents while their Turns still run.
        self._subagent_roots: dict[str, str] = {}
        self._destinations: dict[str, _Destination] = {}
        self._warned: set[str] = set()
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

    def open(self, session_id: str, config: VibeConfigSchema) -> None:
        """Admit the Session's destination; blocking, so call it off the event loop.

        Never raises: a Session whose spans cannot be exported runs untraced.
        A reopened Session keeps its earlier destination until this returns: a
        Turn its earlier open left running may still emit meanwhile.
        """
        self._left.pop(session_id, None)
        try:
            destination = _PROCESS.admit(session_id, config)
        except Exception:
            logger.warning(
                "Could not set up OpenTelemetry export for target Session %s",
                session_id,
                exc_info=True,
            )
            destination = None
        self._warned.discard(session_id)
        if destination is None:
            self._destinations.pop(session_id, None)
        else:
            self._destinations[session_id] = destination

    def snapshot(self, session_id: str) -> _Destination | None:
        return self._destinations.get(session_id)

    def restore(self, session_id: str, destination: _Destination | None) -> None:
        self._warned.discard(session_id)
        if destination is None:
            self._destinations.pop(session_id, None)
        else:
            self._destinations[session_id] = destination

    def forget(self, session_id: str) -> None:
        """The Session left the store; call it before its config goes.

        Closing a Session does not stop the Turn it runs: the Turns traced
        until then keep exporting, with the config it has now, until their
        agent spans end.
        """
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
        self._destinations.pop(session_id, None)
        self._warned.discard(session_id)
        # The Session's model calls whose end has not arrived: one that never
        # does would keep its span, and the prompt on it, for the process.
        for call, owner in list(self._model_calls.items()):
            if owner == session_id:
                del self._model_calls[call]
                _discard_model_span(*call)

    def trace_parent(
        self, *, session_id: str, turn_id: str, agent_config: AgentConfig
    ) -> GenAIRootTraceParent | None:
        """The new Turn's trace parent, or None to leave it untraced."""
        if not self._exporting(session_id):
            destination = self._destinations.get(session_id)
            config = self._config(session_id)
            if (
                destination is not None
                and config is not None
                and _enabled(config)
                and session_id not in self._warned
            ):
                self._warned.add(session_id)
                logger.warning(
                    "Spans of target Session %s are not exported: its "
                    "OpenTelemetry settings changed since it opened; reopen it "
                    "to apply them",
                    session_id,
                )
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
        if (sink := _PROCESS.built) is None:
            return
        # A Turn traced earlier, such as one a stopped process left running,
        # keeps the trace parent it started with: its Session must still
        # export when each of its events arrives.
        if isinstance(event, ModelOperationFinished):
            session_id = self._model_calls.pop((event.action_id, event.attempt), None)
            if session_id is None:
                return
            if self._exporting(session_id):
                sink.emit(event)
            else:
                _discard_model_span(event.action_id, event.attempt)
            return
        session_id = _session_of(event)
        if session_id is not None:
            session_id = self._root_of(session_id)
        if session_id is not None and not self._exporting(session_id):
            return
        if session_id is not None and (turn_id := _turn_of(event)) is not None:
            self._running.setdefault(session_id, set()).add(turn_id)
        if isinstance(event, ModelOperationStarted) and session_id is not None:
            self._model_calls[event.action_id, event.attempt] = session_id
        # Events of untraced Turns carry no parent: the sink drops them.
        sink.emit(event)

    def _emit_agent_end(self, event: AgentOperationFinished) -> None:
        """Export the Turn's agent span if its Session still exports, then
        drop a Session that left once its last traced Turn ends.
        """
        session_id = self._root_of(event.session_id)
        sink = _PROCESS.built
        if sink is not None and self._exporting(session_id):
            sink.emit(event)
        running = self._running.get(session_id)
        if running is not None:
            running.discard(event.turn_id)
            if not running and session_id in self._left:
                self._drop(session_id)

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
        """Whether the Session's spans may leave now: admitted, and its config
        still has both settings on and the destination it opened with.
        """
        destination = self._destinations.get(session_id)
        config = self._config(session_id)
        return (
            destination is not None
            and config is not None
            and _enabled(config)
            and _settings(config) == destination.settings
        )

    def flush(self) -> None:
        """Send the spans still queued; blocking for a few seconds at most."""
        _PROCESS.flush()


class _ProcessSpans:
    """The process's one span pipeline, shared by its stores."""

    def __init__(self) -> None:
        self.built: GenAITelemetrySink | None = None
        self._built_for: tuple[OtelSpanExporterConfig, OtelRedactionMode] | None = None
        # A pipeline whose build raised is not tried again.
        self._failed = False
        self._lock = threading.Lock()
        self._flushing: threading.Thread | None = None
        self._flush_deadline = 0.0

    def admit(self, session_id: str, config: VibeConfigSchema) -> _Destination | None:
        """``config``'s destination if the pipeline sends there, building it first."""
        if not _enabled(config):
            return None
        exporter = build_otel_span_exporter_config(
            config.otel_endpoint, config.get_mistral_provider()
        )
        if exporter is None:
            return None
        key = (exporter, config.otel_redaction)
        with self._lock:
            if self.built is None and not self._failed:
                try:
                    self.built = _build_sink(exporter, config.otel_redaction)
                    self._built_for = key
                except Exception:
                    self._failed = True
                    raise
            if self._built_for != key:
                if self.built is not None:
                    logger.warning(
                        "Spans of target Session %s are not exported: this app "
                        "server already exports spans to another OpenTelemetry "
                        "destination or redaction; restart Vibe to use the "
                        "Session's settings",
                        session_id,
                    )
                else:
                    logger.warning(
                        "Spans of target Session %s are not exported: setting up "
                        "OpenTelemetry export failed earlier in this app server; "
                        "restart Vibe to try again",
                        session_id,
                    )
                return None
        return _Destination(
            exporter=exporter,
            redaction=config.otel_redaction,
            settings=_settings(config),
        )

    def flush(self) -> None:
        if self.built is None:
            return
        from mistralai.observability.otel import observability

        # OpenTelemetry's flush waits for the exporter without a limit. A daemon
        # thread waits instead, which the process ends without; stores closing
        # one after another share its deadline.
        with self._lock:
            if self._flushing is None or not self._flushing.is_alive():
                self._flushing = threading.Thread(
                    target=observability.flush,
                    name="vibe-genai-spans-flush",
                    daemon=True,
                )
                self._flushing.start()
                self._flush_deadline = time.monotonic() + _FLUSH_TIMEOUT_SECONDS
            flushing, deadline = self._flushing, self._flush_deadline
        flushing.join(max(0.0, deadline - time.monotonic()))
        if flushing.is_alive():
            logger.warning(
                "Target Session spans still queued were not sent: the "
                "OpenTelemetry exporter did not answer within %.0f s",
                _FLUSH_TIMEOUT_SECONDS,
            )


_PROCESS = _ProcessSpans()


def _enabled(config: VibeConfigSchema) -> bool:
    return (
        not is_external_monitoring_disabled()
        and config.enable_telemetry
        and config.enable_otel
    )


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


def _discard_model_span(action_id: str, attempt: int) -> None:
    """Drop the ``chat`` span the sink opened for the model call, unsent.

    The sink keeps each started model call, with its prompt, until its end
    arrives, and ending one sends it. It has no public way to drop one, so this
    removes its entry: a span never ended is never exported, and nothing else
    holds it. Without this, a Session that stops exporting during a model call
    would keep that call's prompt in memory until the app server exits.
    """
    if (sink := _PROCESS.built) is not None:
        sink._model_spans.pop(f"model:{action_id}:{attempt}", None)


def _settings(config: VibeConfigSchema) -> tuple[object, ...]:
    """The config values a Session's destination is derived from.

    The Mistral provider's only without ``otel_endpoint``, as in
    ``build_otel_span_exporter_config``: a custom collector ignores it.
    """
    if config.otel_endpoint:
        return (config.otel_endpoint, config.otel_redaction)
    provider = config.get_mistral_provider()
    return (
        config.otel_endpoint,
        config.otel_redaction,
        None if provider is None else (provider.api_base, provider.api_key_env_var),
    )


def _build_sink(
    exporter: OtelSpanExporterConfig, redaction: OtelRedactionMode
) -> GenAITelemetrySink:
    from mistralai.observability.otel import ObservabilityConfig, observability
    from mistralai.vibe.harness.runtime.genai_telemetry_sink import GenAITelemetrySink
    from opentelemetry.sdk._logs.export import LogRecordExporter, LogRecordExportResult
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    class _DroppedLogs(LogRecordExporter):
        def export(self, batch: object) -> LogRecordExportResult:
            return LogRecordExportResult.SUCCESS

        def force_flush(self, timeout_millis: int = 30_000) -> bool:
            return True

        def shutdown(self) -> None:
            return None

    observability.configure(
        ObservabilityConfig(service_name=VIBE_AGENT_NAME, service_version=__version__),
        # ``otel_redaction`` alone decides what is redacted, in the exporter.
        operation_data_transformers=(),
        span_exporter=build_span_exporter(exporter, redaction),
        # Vibe exports spans only. The SDK's metrics stay in process, read by
        # no one; it keeps one aggregate per series, not each value.
        metric_reader=InMemoryMetricReader(),
        log_exporter=_DroppedLogs(),
    )
    return GenAITelemetrySink(include_content=True)


__all__ = ["TargetGenAISpans"]
