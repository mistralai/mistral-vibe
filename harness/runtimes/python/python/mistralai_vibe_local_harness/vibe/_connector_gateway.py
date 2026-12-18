"""Mistral connector gateway transport built on generic MCP HTTP machinery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from http import HTTPStatus
import json
import logging
import time
from typing import TYPE_CHECKING
from urllib.parse import quote

from opentelemetry import trace

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe._http_pool import HttpTransportPool

from mistralai_vibe_local_harness.vibe._connector_models import (
    ConnectorMetadataSource,
    ConnectorNormalizedResult,
    ConnectorRuntimeFailure,
    JsonObject,
    connector_authorization_required,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPAuthorizationRef,
    MCPAuthorizationRejected,
    MCPAuthorizationSnapshot,
    MCPClientInfo,
    MCPHTTPStatusFailure,
    MCPHTTPTransportPolicy,
    MCPRuntimeFailure,
    MCPTransportDisconnected,
    ResolvedMCPServerConfig,
)
from mistralai_vibe_local_harness.vibe._observability import record_connector_operation
from mistralai_vibe_local_harness.vibe._ssl import ClientCertificate

logger = logging.getLogger(__name__)
_tracer = trace.get_tracer(__name__)

# The gateway records this header on the usage of the call.
_METADATA_HEADER = "x-metadata"
# Keys that identify one model call; a connector call sends the Session's keys only.
_PER_CALL_METADATA_KEYS = frozenset({"call_type", "message_id"})


class ConnectorGatewayClient:
    """Calls connector tools through the gateway.

    ``headers_resolver`` supplies the request headers for each call. It may
    raise ``ConnectorRuntimeFailure`` to choose the call's failure; any other
    exception fails the call as ``connector_authorization_required``.
    """

    def __init__(  # noqa: PLR0913 - explicit keyword-only gateway dependencies
        self,
        *,
        base_url: str,
        api_key: str,
        enable_system_trust_store: bool = False,
        client_certificate: ClientCertificate | None = None,
        startup_timeout_s: float = 30.0,
        tool_timeout_s: float = 300.0,
        headers_resolver: Callable[[str], Awaitable[Mapping[str, str]]] | None = None,
        user_agent: str | None = None,
        http_transport_pool: HttpTransportPool | None = None,
        client_info: MCPClientInfo | None = None,
        metadata: ConnectorMetadataSource | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._headers_resolver = headers_resolver
        self._metadata = metadata
        self._http_policy = MCPHTTPTransportPolicy(
            enable_system_trust_store=enable_system_trust_store,
            client_certificate=client_certificate,
            user_agent=user_agent,
            http_transport_pool=http_transport_pool,
            client_info=client_info,
        )
        self._startup_timeout_s = startup_timeout_s
        self._tool_timeout_s = tool_timeout_s
        self._closed = False
        # A source that keeps failing would warn on each call; after the first warning it logs at debug.
        self._metadata_failed = False

    async def call(
        self,
        *,
        raw_connector_id: str,
        remote_tool_name: str,
        arguments: JsonObject,
        session_id: str | None = None,
    ) -> ConnectorNormalizedResult:
        started_at = time.perf_counter()
        with _tracer.start_as_current_span("connector.gateway.call") as span:
            span.set_attribute("mistral_ai.vibe_harness.backend", "unified")
            try:
                result = await self._call(
                    raw_connector_id=raw_connector_id,
                    remote_tool_name=remote_tool_name,
                    arguments=arguments,
                    session_id=session_id,
                )
            except asyncio.CancelledError:
                span.set_attribute(
                    "mistral_ai.vibe_harness.connector.outcome", "cancelled"
                )
                record_connector_operation(
                    time.perf_counter() - started_at,
                    operation="gateway_call",
                    outcome="cancelled",
                )
                logger.info(
                    "Connector gateway call cancelled",
                    extra={
                        "connector_operation": "gateway_call",
                        "connector_outcome": "cancelled",
                    },
                )
                raise
            except ConnectorRuntimeFailure as exc:
                span.set_attribute(
                    "mistral_ai.vibe_harness.connector.outcome", "failure"
                )
                span.set_attribute("error.type", exc.code)
                if exc.before_call_step is not None:
                    span.set_attribute(
                        "mistral_ai.vibe_harness.connector.before_call_step",
                        exc.before_call_step,
                    )
                record_connector_operation(
                    time.perf_counter() - started_at,
                    operation="gateway_call",
                    outcome="failure",
                    error_type=exc.code,
                )
                logger.warning(
                    "Connector gateway call failed",
                    extra={
                        "connector_operation": "gateway_call",
                        "connector_outcome": "failure",
                        "error_type": exc.code,
                        "before_call_step": exc.before_call_step,
                    },
                )
                raise
            span.set_attribute("mistral_ai.vibe_harness.connector.outcome", "success")
            record_connector_operation(
                time.perf_counter() - started_at,
                operation="gateway_call",
                outcome="success",
            )
            logger.debug(
                "Connector gateway call completed",
                extra={
                    "connector_operation": "gateway_call",
                    "connector_outcome": "success",
                },
            )
            return result

    async def _call(
        self,
        *,
        raw_connector_id: str,
        remote_tool_name: str,
        arguments: JsonObject,
        session_id: str | None = None,
    ) -> ConnectorNormalizedResult:
        if self._closed:
            raise ConnectorRuntimeFailure(
                "connector_runtime_closed", "Connector gateway is closed"
            )
        encoded_id = quote(raw_connector_id, safe="")
        server = ResolvedMCPServerConfig(
            name="connector-gateway",
            transport="streamable-http",
            url=f"{self._base_url}/v1/connectors-gateway/{encoded_id}/mcp",
            authorization=MCPAuthorizationRef(
                server_name="connector-gateway",
                server_fingerprint="connector-gateway",
                kind="static",
                descriptor_revision="connector-gateway/v1",
            ),
            startup_timeout_s=self._startup_timeout_s,
            tool_timeout_s=self._tool_timeout_s,
            sampling_enabled=False,
        )
        headers: Mapping[str, str] = {"Authorization": f"Bearer {self._api_key}"}
        if self._headers_resolver is not None:
            try:
                headers = await self._headers_resolver(str(server.url))
            except ConnectorRuntimeFailure:
                # The resolver chose the failure, for example a retryable one
                # while its credential is briefly out of reach.
                raise
            except Exception:
                raise connector_authorization_required() from None
        try:
            metadata = self._metadata() if self._metadata is not None else None
            session_metadata = {
                key: value
                for key, value in (metadata or {}).items()
                if key not in _PER_CALL_METADATA_KEYS
            }
            attribution = (
                {_METADATA_HEADER: json.dumps(session_metadata, separators=(",", ":"))}
                if session_metadata
                else {}
            )
        except Exception as error:
            # Metadata only attributes the call: a failing source must not fail it.
            log = logger.debug if self._metadata_failed else logger.warning
            self._metadata_failed = True
            log(
                "Connector call metadata unavailable for session %s, sending none: %s",
                session_id,
                type(error).__name__,
            )
            attribution = {}
        headers = {**headers, **attribution}
        authorization = MCPAuthorizationSnapshot(
            headers=headers,
            connection_revision="connector-gateway/v1",
            descriptor_revision="connector-gateway/v1",
        )
        # Imported on use: the MCP SDK is slow to import and most sessions skip it.
        from mistralai_vibe_local_harness.vibe._mcp_transport import (
            SESSION_ID_META_KEY,
            call_http,
        )

        try:
            result = await call_http(
                server,
                authorization,
                http_transport_policy=self._http_policy,
                tool_name=remote_tool_name,
                arguments=arguments,
                # The gateway relays request `_meta` to the connector's server.
                meta={SESSION_ID_META_KEY: session_id} if session_id else None,
            )
        except asyncio.CancelledError:
            raise
        except MCPAuthorizationRejected as exc:
            raise connector_authorization_required() from exc
        except MCPHTTPStatusFailure as exc:
            if exc.status_code == HTTPStatus.FORBIDDEN:
                raise connector_authorization_required() from exc
            if exc.status_code == HTTPStatus.NOT_FOUND:
                raise ConnectorRuntimeFailure(
                    "connector_not_found",
                    "Connector gateway route was not found",
                    before_call_step=exc.before_call_step,
                ) from exc
            if exc.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                # The same call succeeds once the gateway's window resets.
                raise ConnectorRuntimeFailure(
                    "connector_rate_limited",
                    "Connector gateway rate limit reached",
                    retryable=True,
                    retry_after_s=exc.retry_after_s,
                    before_call_step=exc.before_call_step,
                ) from exc
            raise ConnectorRuntimeFailure(
                "connector_gateway_failed",
                "Connector gateway returned an HTTP error",
                before_call_step=exc.before_call_step,
            ) from exc
        except MCPTransportDisconnected as exc:
            raise ConnectorRuntimeFailure(
                "connector_transport_failed",
                "Connector gateway transport disconnected",
                retryable=True,
                before_call_step=exc.before_call_step,
            ) from exc
        except MCPRuntimeFailure as exc:
            if exc.code == "mcp_timeout":
                raise ConnectorRuntimeFailure(
                    "connector_timeout",
                    "Connector gateway timed out",
                    retryable=True,
                    before_call_step=exc.before_call_step,
                ) from exc
            if exc.code in {"mcp_invalid_payload", "mcp_invalid_result"}:
                raise ConnectorRuntimeFailure(
                    "connector_invalid_result",
                    "Connector gateway returned an invalid result",
                    before_call_step=exc.before_call_step,
                ) from exc
            raise ConnectorRuntimeFailure(
                "connector_gateway_failed",
                "Connector gateway call failed",
                before_call_step=exc.before_call_step,
            ) from exc
        return ConnectorNormalizedResult(
            content=result.content,
            structured_content=result.structured_content,
            meta=result.meta,
            is_error=result.is_error,
        )

    async def aclose(self) -> None:
        started_at = time.perf_counter()
        self._closed = True
        record_connector_operation(
            time.perf_counter() - started_at, operation="cleanup", outcome="success"
        )


__all__ = ["ConnectorGatewayClient"]
