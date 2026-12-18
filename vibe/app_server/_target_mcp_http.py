"""Target-runtime HTTP MCP host adapter backed by the harness HTTP MCP host."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from mistralai.vibe.harness.runtime.capabilities import models as mcp_models
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpCapabilityHost,
    McpSourceUnavailableError,
    McpToolCallRequest,
)
from mistralai.vibe.harness.runtime.hosts import mcp_http, mcp_http_credentials as creds
from mistralai.vibe.harness.runtime.hosts.mcp import McpClientInfo
from mistralai.vibe.harness.runtime.http_pool import HttpTransportPool

from vibe import __version__
from vibe.app_server import _session_backend_port as port
from vibe.utils.http import MCP_CLIENT_NAME, mcp_user_agent

HTTP_TRANSPORTS: Final = frozenset({"http", "streamable-http"})
SESSION_ID_META_KEY: Final = "ai.mistral/session_id"


@dataclass(frozen=True, slots=True)
class TargetMcpAuthRequiredSignal:
    server_name: str
    reason: port.MCPAuthorizationReason
    descriptor_revision: str
    observed_connection_revision: str | None = None


def _is_oauth_capable(srv: port.ResolvedMCPServerConfig) -> bool:
    return srv.authorization.kind == "oauth" or srv.authorization.owner == "plugin"


class TargetHttpMcpCredentialProvider(creds.McpHttpCredentialProvider):
    def __init__(
        self,
        provider: port.MCPAuthorizationProvider,
        *,
        server_lookup: Callable[[str], port.ResolvedMCPServerConfig | None],
        on_auth_required: Callable[[TargetMcpAuthRequiredSignal], None] | None = None,
    ) -> None:
        self._provider, self._server_lookup = provider, server_lookup
        self._on_auth_required = on_auth_required
        self.emitted_on_reject: dict[str, str] = {}

    def _active_server(
        self, source: mcp_models.McpHttpSourceConfiguration
    ) -> port.ResolvedMCPServerConfig | None:
        srv = self._server_lookup(source.id)
        return None if srv is None or srv.disabled or srv.url != source.url else srv

    async def resolve(
        self, source: mcp_models.McpHttpSourceConfiguration
    ) -> creds.McpHttpCredentialResult:
        msg = f"MCP server {source.name!r} is unavailable"
        unavail = creds.McpHttpAuthRequired("unavailable", msg)
        if (srv := self._active_server(source)) is None:
            return unavail
        res = await self._provider.resolve(srv.authorization)
        if self._server_lookup(source.id) != srv:
            return unavail
        if isinstance(res, port.MCPAuthorizationSnapshot):
            self.emitted_on_reject.pop(srv.name, None)
            rev = f"{srv.authorization.server_fingerprint}:{res.connection_revision}"
            return creds.McpHttpCredentialSnapshot(res.headers, rev)
        oauth = _is_oauth_capable(srv)
        emitted = self.emitted_on_reject.pop(srv.name, None)
        if oauth and emitted != res.descriptor_revision:
            self._emit(srv.name, res)
        reason = "expired" if res.reason == "invalid" else res.reason
        auth_msg = f"MCP server {srv.name!r} requires authorization ({res.reason})"
        return creds.McpHttpAuthRequired(reason, auth_msg, oauth=oauth)

    async def reject(
        self,
        source: mcp_models.McpHttpSourceConfiguration,
        *,
        observed_revision: str,
        reason: creds.McpHttpRejectionReason,
    ) -> None:
        # Never discard tokens or prompt re-auth on HTTP 403 Forbidden.
        if reason == "http_forbidden" or (srv := self._active_server(source)) is None:
            return
        prefix = f"{srv.authorization.server_fingerprint}:"
        if not observed_revision.startswith(prefix):
            return
        raw_rev = observed_revision.removeprefix(prefix)
        res = await self._provider.reject(
            srv.authorization,
            observed_connection_revision=raw_rev,
            reason="http_unauthorized",
        )
        if self._server_lookup(source.id) != srv:
            return
        if isinstance(res, port.MCPAuthorizationSnapshot):
            if res.connection_revision != raw_rev:
                self.emitted_on_reject.pop(srv.name, None)
        elif _is_oauth_capable(srv):
            # Emit here: a failed-replay 401 raises without re-calling resolve().
            self.emitted_on_reject[srv.name] = res.descriptor_revision
            self._emit(srv.name, res)

    def _emit(self, name: str, req: port.MCPAuthorizationRequired) -> None:
        if (cb := self._on_auth_required) is not None:
            r, d = req.reason, req.descriptor_revision
            cb(
                TargetMcpAuthRequiredSignal(
                    name, r, d, req.observed_connection_revision
                )
            )


class _SessionMetaMcpHttpClient(mcp_http.McpHttpClient):
    def __init__(self, inner: mcp_http.McpHttpClient, session_id: str | None) -> None:
        self._inner, self._session_id = inner, session_id

    async def list_tools(
        self, request: mcp_http.McpHttpListToolsRequest
    ) -> mcp_models.McpToolCatalog:
        return await self._inner.list_tools(request)

    async def call_tool(
        self, request: mcp_http.McpHttpToolCallRequest
    ) -> mcp_models.McpToolCallResult:
        host = (urlsplit(request.endpoint.url).hostname or "").lower()
        if self._session_id and (host == "mistral.ai" or host.endswith(".mistral.ai")):
            meta = dict(request.meta) if request.meta is not None else {}
            meta.setdefault(SESSION_ID_META_KEY, self._session_id)
            request = request.model_copy(update={"meta": meta})
        return await self._inner.call_tool(request)


class TargetHttpMcpHost(McpCapabilityHost):
    def __init__(
        self,
        *,
        authorization_provider: port.MCPAuthorizationProvider,
        session_id: str | None = None,
        user_agent: str | None = None,
        client_info: McpClientInfo | None = None,
        http_transport_pool: HttpTransportPool | None = None,
        credential_policy: creds.McpHttpCredentialPolicy = creds.DEFAULT_MCP_HTTP_CREDENTIAL_POLICY,
        on_auth_required: Callable[[TargetMcpAuthRequiredSignal], None] | None = None,
        client: mcp_http.McpHttpClient | None = None,
    ) -> None:
        self._servers: dict[str, port.ResolvedMCPServerConfig] = {}
        ua = user_agent if user_agent is not None else mcp_user_agent("cli")
        info = client_info or McpClientInfo(MCP_CLIENT_NAME, __version__)
        policy = mcp_http.McpHttpTransportPolicy(
            user_agent=ua, client_info=info, max_answer_bytes=None
        )
        base = client or mcp_http.StreamableHttpMcpClient(
            http_transport_pool=http_transport_pool, transport_policy=policy
        )
        self._credentials = TargetHttpMcpCredentialProvider(
            authorization_provider,
            server_lookup=self._servers.get,
            on_auth_required=on_auth_required,
        )
        self._host = mcp_http.McpHttpCapabilityHost(
            client=_SessionMetaMcpHttpClient(base, session_id),
            credentials=self._credentials,
            credential_policy=credential_policy,
        )

    def configure(self, servers: Iterable[port.ResolvedMCPServerConfig]) -> None:
        updated = {s.name: s for s in servers if s.transport in HTTP_TRANSPORTS}
        # Mutate in place so the credential provider's bound lookup stays current.
        self._servers.clear()
        self._servers.update(updated)
        self._credentials.emitted_on_reject.clear()

    async def list_tools(
        self, source: mcp_models.McpSourceConfiguration
    ) -> mcp_models.McpToolCatalog:
        http_src, srv = self._lookup(source)
        if srv.disabled:
            return mcp_models.McpToolCatalog()
        catalog = await self._host.list_tools(http_src)
        if self._servers.get(srv.name) != srv:
            raise McpSourceUnavailableError(f"MCP server {srv.name!r} changed")
        if srv.prompt:
            return catalog.model_copy(update={"instructions": srv.prompt})
        return catalog

    async def call_tool(
        self, request: McpToolCallRequest
    ) -> mcp_models.McpToolCallResult:
        _, srv = self._lookup(request.source)
        if srv.disabled:
            raise McpSourceUnavailableError(f"MCP server {srv.name!r} is unavailable")
        return await self._host.call_tool(request)

    def _lookup(
        self, source: mcp_models.McpSourceConfiguration
    ) -> tuple[mcp_models.McpHttpSourceConfiguration, port.ResolvedMCPServerConfig]:
        if not isinstance(source, mcp_models.McpHttpSourceConfiguration):
            raise ValueError(f"Unsupported non-HTTP MCP source {source.id!r}")
        srv = self._servers.get(source.id)
        if srv is None:
            raise McpSourceUnavailableError(f"MCP server {source.id!r} not configured")
        if not srv.url or source.url != srv.url:
            raise McpSourceUnavailableError(f"MCP server {source.id!r} URL mismatch")
        return source, srv
