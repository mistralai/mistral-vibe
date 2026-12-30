"""Process-owned, lazy OpenTelemetry plumbing for Vibe app servers.

Contract:
- ``ProcessOtel`` owns the OTLP pipeline and export destination for the process
  lifetime; destination or credential changes require a restart.
- Per-Turn emission is decided per Session from its effective config, including
  the live admin layer; emitters gate on ``ProcessOtel.facade`` (``None`` when
  disabled or not yet configured).
- Redaction runs via ``operation_data_transformers`` on the facade, so only
  data passed through ``facade.operation(...)`` is redacted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from vibe import __version__
from vibe.core.config import DEFAULT_MISTRAL_API_ENV_KEY, OtelRedactionMode
from vibe.core.config._defaults import PUBLIC_REGIONAL_MISTRAL_API_HOSTS
from vibe.core.config._external_monitoring import is_external_monitoring_disabled
from vibe.core.tracing import (
    DEFAULT_OTEL_ENDPOINT,
    EXTRA_STRICT_REDACTION_SENSITIVE_KEYS,
    MISTRAL_OTEL_PATH,
    VIBE_AGENT_NAME,
    _normalize_url,
    _url_origin,
    get_default_otel_server_url,
)
from vibe.observability.logging import logger
from vibe.utils.api_keys import (
    process_keyring_reads,
    resolve_api_key,
    uses_cli_oidc_credential,
)
from vibe.utils.http import get_server_url_from_api_base
from vibe.utils.keyring_reads import after_keyring_reads

if TYPE_CHECKING:
    from mistralai.observability.otel import Observability, OperationDataTransformer
    from opentelemetry.metrics import Meter
    from opentelemetry.sdk._logs.export import LogRecordExporter
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export import SpanExporter

    from vibe.core.config.models import ProviderConfig
    from vibe.core.config.otel import OtelConfig
    from vibe.core.config.vibe_schema import VibeConfigSchema

# Runs last in 10s TERMINATION_DEADLINE_S (4s tool stop): os._exit can preempt flushing.
_SHUTDOWN_TIMEOUT_SECONDS = 5.0
_STARTUP_KEYRING_TIMEOUT_SECONDS = 1.0
_OTLP_SAFE_HEADERS = frozenset({"content-type", "content-encoding", "user-agent"})


@dataclass(frozen=True, slots=True)
class _ExportTarget:
    endpoint: str
    headers: dict[str, str] | None = None
    use_cli_oidc: bool = False
    allow_env_headers: bool = False


def _normalized_host(url: str) -> str | None:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.lower().rstrip(".") or None if host else None


def _classify_otel_endpoint(
    otel_endpoint: str, mistral_provider: ProviderConfig | None
) -> tuple[str, bool, str]:
    raw = otel_endpoint.strip().rstrip("/")
    base = get_default_otel_server_url(mistral_provider)
    prov_endpoint = urljoin(base, MISTRAL_OTEL_PATH).rstrip("/")
    if not raw:
        return prov_endpoint, True, prov_endpoint
    normalized = _normalize_url(raw)
    if normalized is not None and normalized == _normalize_url(DEFAULT_OTEL_ENDPOINT):
        return DEFAULT_OTEL_ENDPOINT, True, prov_endpoint
    if normalized is not None and normalized == _normalize_url(prov_endpoint):
        return prov_endpoint, True, prov_endpoint
    return raw, False, prov_endpoint


def effective_otel_endpoint(
    otel_endpoint: str, mistral_provider: ProviderConfig | None
) -> str:
    """Resolve the effective OTLP base endpoint from config and Mistral provider."""
    endpoint, _, _ = _classify_otel_endpoint(otel_endpoint, mistral_provider)
    return endpoint


def _resolve_export_target(config: OtelConfig) -> _ExportTarget | None:
    if (
        is_external_monitoring_disabled()
        or not config.enable_telemetry
        or not config.enable_otel
    ):
        return None
    prov = config.mistral_provider
    endpoint, is_default, prov_endpoint = _classify_otel_endpoint(
        config.otel_endpoint, prov
    )
    if is_default:
        return _default_export_target(config, endpoint)
    raw_host = _normalized_host(endpoint)
    host_urls = (
        DEFAULT_OTEL_ENDPOINT,
        prov_endpoint,
        *(() if prov is None else (prov.api_base,)),
    )
    mistral_hosts = set(PUBLIC_REGIONAL_MISTRAL_API_HOSTS) | {
        host for url in host_urls if (host := _normalized_host(url)) is not None
    }
    return _ExportTarget(
        endpoint,
        allow_env_headers=raw_host is not None and raw_host not in mistral_hosts,
    )


def _default_export_target(config: OtelConfig, endpoint: str) -> _ExportTarget | None:
    prov = config.mistral_provider
    resolved_base = (
        get_server_url_from_api_base(prov.api_base) if prov is not None else None
    )
    endpoint_origin = _url_origin(endpoint)
    same_origin = (
        resolved_base is not None
        and endpoint_origin is not None
        and endpoint_origin == _url_origin(resolved_base)
    )
    key_env = (
        prov.api_key_env_var if prov is not None and same_origin else None
    ) or DEFAULT_MISTRAL_API_ENV_KEY
    if uses_cli_oidc_credential(key_env):
        from vibe.setup.auth._oidc_runtime import has_stored_oidc_session

        if not has_stored_oidc_session():
            logger.warning("OTEL enabled but CLI OIDC session is missing; disabled.")
            return None
        return _ExportTarget(endpoint, use_cli_oidc=True)
    if not (api_key := resolve_api_key(key_env, allow_oidc=False)):
        logger.warning("OTEL enabled but %s is not set; disabled.", key_env)
        return None
    return _ExportTarget(endpoint, headers={"Authorization": f"Bearer {api_key}"})


def _dropped_log_exporter() -> LogRecordExporter:
    from opentelemetry.sdk._logs.export import LogRecordExporter, LogRecordExportResult

    class _DroppedLogs(LogRecordExporter):
        def export(self, batch: object) -> LogRecordExportResult:
            return LogRecordExportResult.SUCCESS

        def force_flush(self, timeout_millis: int = 30_000) -> bool:
            return True

        def shutdown(self) -> None:
            return None

    return _DroppedLogs()


def _safe_shutdown(obs: Observability, timeout_ms: int) -> None:
    try:
        obs.shutdown(timeout_millis=timeout_ms)
    except Exception:
        logger.warning("OpenTelemetry shutdown failed.", exc_info=True)


def _shutdown_bounded(obs: Observability, timeout: float) -> None:
    thread = threading.Thread(
        target=_safe_shutdown, args=(obs, int(timeout * 1000)), daemon=True
    )
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        logger.warning("OTel shutdown timed out after %.0fs.", timeout)


def _build_strict_span_exporter(target: _ExportTarget) -> SpanExporter:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        DEFAULT_TRACES_EXPORT_PATH,
        OTLPSpanExporter,
    )

    url = urljoin(f"{target.endpoint}/", DEFAULT_TRACES_EXPORT_PATH.lstrip("/"))
    allowed = _OTLP_SAFE_HEADERS | frozenset(k.lower() for k in (target.headers or ()))
    if target.use_cli_oidc:
        from opentelemetry.exporter.http.transport._base import (
            BaseHTTPResult,
            BaseHTTPTransport,
        )

        from vibe.setup.auth._oidc_otel import OidcOTelTransport

        class _FilteredTransport(BaseHTTPTransport):
            def __init__(self, inner: BaseHTTPTransport) -> None:
                self._inner = inner

            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str] | None = None,
                timeout: float | None = None,
                data: bytes | None = None,
            ) -> BaseHTTPResult:
                kept = (
                    {k: v for k, v in headers.items() if k.lower() in allowed}
                    if headers is not None
                    else None
                )
                return self._inner.request(
                    method, url, headers=kept, timeout=timeout, data=data
                )

            def close(self) -> None:
                self._inner.close()

            def is_connection_error(self, exception: Exception | None) -> bool:
                return self._inner.is_connection_error(exception)

        return OTLPSpanExporter(
            endpoint=url, _transport=_FilteredTransport(OidcOTelTransport())
        )

    import requests

    class _FilteredSession(requests.Session):
        def prepare_request(
            self, request: requests.Request
        ) -> requests.PreparedRequest:
            if request.headers:
                request.headers = {
                    k: v for k, v in request.headers.items() if k.lower() in allowed
                }
            return super().prepare_request(request)

    return OTLPSpanExporter(
        endpoint=url, headers=target.headers, session=_FilteredSession()
    )


def _create_observability(
    config: OtelConfig,
    target: _ExportTarget,
    span_exporter: SpanExporter | None,
    metric_reader: InMemoryMetricReader,
) -> Observability:
    from mistralai.observability.otel import (
        DEFAULT_SENSITIVE_ATTRIBUTE_KEYS,
        AttributeRedactionPolicy,
        Observability,
        ObservabilityConfig,
        RegexRedactionPolicy,
    )

    policy: tuple[OperationDataTransformer, ...] = {
        OtelRedactionMode.STRICT: (
            AttributeRedactionPolicy(
                sensitive_keys=DEFAULT_SENSITIVE_ATTRIBUTE_KEYS
                | EXTRA_STRICT_REDACTION_SENSITIVE_KEYS
            ),
        ),
        OtelRedactionMode.NONE: (),
    }.get(config.otel_redaction, (RegexRedactionPolicy(),))
    exporter, created = span_exporter, None
    if exporter is None and not target.allow_env_headers:
        exporter = created = _build_strict_span_exporter(target)
    try:
        obs_cfg = ObservabilityConfig(
            enabled=True,
            service_name=VIBE_AGENT_NAME,
            service_version=__version__,
            endpoint=target.endpoint,
            headers=target.headers,
        )
        # Traces only: metrics stay in memory (``self._metric_reader``, for a
        # process-local consumer such as the event loop health summary) and
        # logs are dropped.
        return Observability.create(
            obs_cfg,
            operation_data_transformers=policy,
            span_exporter=exporter,
            metric_reader=metric_reader,
            log_exporter=_dropped_log_exporter(),
        )
    except Exception:
        if created is not None:
            try:
                created.shutdown()
            except Exception:
                logger.warning("OTel exporter cleanup failed.", exc_info=True)
        raise


class ProcessOtel:
    """Lazy, single-shot, isolated process-level OpenTelemetry owner."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._obs: Observability | None = None
        self._metric_reader: InMemoryMetricReader | None = None
        self._endpoint: str | None = None
        self._configured_redaction: OtelRedactionMode | None = None
        self._enabled = False
        self._configure_claimed = False
        self._configured = False
        self._configure_started = False
        self._closing = False
        self._shutdown_started = False
        self._configure_task: asyncio.Task[None] | None = None
        self._shutting_down: threading.Thread | None = None
        self._shutdown_deadline = 0.0

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def configured(self) -> bool:
        with self._lock:
            return self._configured

    @property
    def configured_endpoint(self) -> str | None:
        with self._lock:
            return self._endpoint if self._enabled else None

    @property
    def configured_redaction(self) -> OtelRedactionMode | None:
        with self._lock:
            return self._configured_redaction if self._enabled else None

    @property
    def facade(self) -> Observability | None:
        with self._lock:
            return self._obs if self._enabled else None

    @property
    def meter(self) -> Meter | None:
        """This process's own OpenTelemetry meter, once configured and enabled.

        Bound to the isolated ``MeterProvider`` this owner builds for itself,
        never the OpenTelemetry global API: ``ProcessOtel`` installs no
        globals (every owner's pipeline is independent), so an instrument
        created from ``opentelemetry.metrics.get_meter`` would never reach
        this reader or any exporter this owner configures. ``None`` until
        ``configure``/``start_configure`` finishes, or when disabled.
        """
        with self._lock:
            if not self._enabled or self._obs is None:
                return None
            return self._obs._sdk().meter

    @property
    def metric_reader(self) -> InMemoryMetricReader | None:
        """This owner's in-memory metric reader, once configured and enabled.

        Lets a process-local consumer (the event loop health summary) read
        its own instruments back without waiting for an exporter.
        """
        with self._lock:
            return self._metric_reader if self._enabled else None

    def state_snapshot(
        self,
    ) -> tuple[Observability | None, bool, str | None, OtelRedactionMode | None]:
        """Return ``(facade, configured, configured_endpoint, configured_redaction)`` under one lock."""
        with self._lock:
            if self._enabled:
                return (
                    self._obs,
                    self._configured,
                    self._endpoint,
                    self._configured_redaction,
                )
            return None, self._configured, None, None

    def start_configure(
        self, *, user_config: Mapping[str, Any] | None = None
    ) -> asyncio.Task[None] | None:
        """Schedule background configuration once, inheriting caller ContextVars."""
        with self._lock:
            if (
                self._closing
                or self._shutdown_started
                or self._configure_claimed
                or self._configured
                or self._configure_started
            ):
                return None
            task = asyncio.create_task(
                configure_process_otel(self, user_config=user_config)
            )
            self._configure_started = True
            self._configure_task = task
        return task

    def configure(
        self, config: OtelConfig, *, span_exporter: SpanExporter | None = None
    ) -> None:
        """Configure this owner's isolated trace pipeline once from ``config``."""
        self._configure(config, target=None, span_exporter=span_exporter)

    def _configure(
        self,
        config: OtelConfig,
        *,
        target: _ExportTarget | None,
        span_exporter: SpanExporter | None = None,
    ) -> None:
        with self._lock:
            if (
                self._closing
                or self._shutdown_started
                or self._configure_claimed
                or self._configured
            ):
                return
            self._configure_claimed = True

        obs: Observability | None = None
        reader: InMemoryMetricReader | None = None
        endpoint: str | None = None
        redaction: OtelRedactionMode | None = None
        mark_configured = False
        try:
            if config.enable_telemetry and config.enable_otel:
                resolved = _resolve_export_target(config) if target is None else target
                if resolved is not None:
                    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

                    reader = InMemoryMetricReader()
                    obs = _create_observability(config, resolved, span_exporter, reader)
                    endpoint = resolved.endpoint
                    redaction = config.otel_redaction
            mark_configured = True
        except Exception:
            logger.warning("Could not configure OTel export; disabled.", exc_info=True)
            mark_configured = True
        finally:
            discarded: Observability | None = None
            with self._lock:
                if obs is not None and not (self._closing or self._shutdown_started):
                    self._obs = obs
                    self._metric_reader = reader
                    self._endpoint = endpoint
                    self._configured_redaction = redaction
                    self._enabled = True
                elif obs is not None:
                    discarded = obs
                if mark_configured:
                    self._configured = True
            if discarded is not None:
                _shutdown_bounded(discarded, _SHUTDOWN_TIMEOUT_SECONDS)

    async def close(self) -> None:
        """Cancel any pending configure task, then flush and shut down."""
        with self._lock:
            self._closing = True
            self._enabled = False
            self._configured_redaction = None
            task = self._configure_task
        try:
            if task is not None:
                if not task.done():
                    task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    if (
                        cur := asyncio.current_task()
                    ) is not None and cur.cancelling() > 0:
                        raise
                except Exception:
                    logger.warning(
                        "OTel background configuration failed.", exc_info=True
                    )
        finally:
            if task is not None and task.done():
                with self._lock:
                    if self._configure_task is task:
                        self._configure_task = None
            await asyncio.to_thread(self.shutdown)

    def shutdown(self) -> None:
        """Flush and shut down the owned SDK within a bounded deadline."""
        timeout = _SHUTDOWN_TIMEOUT_SECONDS
        with self._lock:
            self._enabled = False
            self._configured_redaction = None
            if not self._shutdown_started:
                self._shutdown_started = True
                if self._obs is not None:
                    args = (self._obs, int(timeout * 1000))
                    self._shutting_down = threading.Thread(
                        target=_safe_shutdown, args=args, daemon=True
                    )
                    self._shutting_down.start()
                    self._shutdown_deadline = time.monotonic() + timeout
            thread, deadline = self._shutting_down, self._shutdown_deadline
        if thread is not None:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                logger.warning("OTel shutdown timed out after %.0fs.", timeout)

    def _mark_configured(self) -> None:
        with self._lock:
            if not (
                self._closing
                or self._shutdown_started
                or self._configure_claimed
                or self._configured
            ):
                self._configure_claimed = True
                self._configured = True


async def configure_process_otel(
    otel: ProcessOtel, *, user_config: Mapping[str, Any] | None = None
) -> None:
    """Load process OTel settings and configure ``otel`` off the loop."""
    if is_external_monitoring_disabled():
        otel._mark_configured()
        return
    from vibe.core.config.otel import build_process_otel_config

    try:
        config = await build_process_otel_config(user_config=user_config)
    except Exception:
        logger.warning("Could not read OTel config; disabled.", exc_info=True)
        otel._mark_configured()
        return
    if not config.enable_telemetry or not config.enable_otel:
        otel._mark_configured()
        return
    if process_keyring_reads().on_its_loop():
        try:
            target = await after_keyring_reads(
                lambda: _resolve_export_target(config),
                timeout=_STARTUP_KEYRING_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.warning("Could not configure OTel export; disabled.", exc_info=True)
            otel._mark_configured()
            return
        if target is not None:
            await asyncio.to_thread(otel._configure, config, target=target)
        else:
            otel._mark_configured()
    else:
        await asyncio.to_thread(otel.configure, config)


_REDACTION_RANK = {"none": 0, "default": 1, "strict": 2}
_GATE_WARNINGS = {
    "disabled": "Spans of %s Session %s are not exported: OpenTelemetry was disabled at process startup; restart Vibe to enable it",
    "stricter": "Spans of %s Session %s are not exported: effective otel_redaction (%s) is stricter than the process OpenTelemetry redaction (%s); restart Vibe to apply it",
    "looser": "%s Session %s effective otel_redaction (%s) is looser than the process OpenTelemetry redaction (%s); continuing to export with the process redaction until Vibe restarts",
    "endpoint": "%s Session %s effective otel_endpoint (%s) differs from the process OpenTelemetry destination (%s); continuing to export to the process destination until Vibe restarts",
}


class SessionOtelGate:
    def __init__(self, otel: ProcessOtel | None, runtime: str) -> None:
        self._otel, self._runtime = otel, runtime
        self._warned: set[tuple[str, str]] = set()

    def forget(self, session_id: str) -> None:
        self._warned = {key for key in self._warned if key[0] != session_id}

    def _warn_once(self, session_id: str, kind: str, *args: object) -> None:
        if (key := (session_id, kind)) not in self._warned:
            self._warned.add(key)
            logger.warning(_GATE_WARNINGS[kind], *args)

    @staticmethod
    def _stricter(want: OtelRedactionMode, have: OtelRedactionMode | None) -> bool:
        return have is not None and _REDACTION_RANK[want] > _REDACTION_RANK[have]

    @staticmethod
    def session_enabled(config: VibeConfigSchema | None) -> bool:
        if is_external_monitoring_disabled():
            return False
        return config is not None and config.enable_telemetry and config.enable_otel

    def can_export(self, config: VibeConfigSchema) -> bool:
        if self._otel is None or not self.session_enabled(config):
            return False
        facade, _, _, redaction = self._otel.state_snapshot()
        return facade is not None and not self._stricter(
            config.otel_redaction, redaction
        )

    def resolve_facade(
        self, session_id: str, config: VibeConfigSchema | None
    ) -> Observability | None:
        if config is None or self._otel is None or not self.session_enabled(config):
            return None
        facade, configured, endpoint, redaction = self._otel.state_snapshot()
        if facade is None:
            if configured:
                self._warn_once(session_id, "disabled", self._runtime, session_id)
            return None
        cap = self._runtime.capitalize()
        if redaction is not None and config.otel_redaction != redaction:
            stricter = self._stricter(config.otel_redaction, redaction)
            kind, label = ("stricter", self._runtime) if stricter else ("looser", cap)
            vals = (config.otel_redaction.value, redaction.value)
            self._warn_once(session_id, kind, label, session_id, *vals)
            if stricter:
                return None
        desired = effective_otel_endpoint(
            config.otel_endpoint, config.get_mistral_provider()
        )
        if endpoint is not None and _normalize_url(desired) != _normalize_url(endpoint):
            self._warn_once(session_id, "endpoint", cap, session_id, desired, endpoint)
        return facade


__all__ = [
    "ProcessOtel",
    "SessionOtelGate",
    "configure_process_otel",
    "effective_otel_endpoint",
]
