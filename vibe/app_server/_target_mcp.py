from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from mistralai.vibe.harness.app_server.session import (
    McpHostSourceConfiguration as AgentMcpHostSource,
    McpHttpSourceConfiguration as AgentMcpHttpSource,
)
from mistralai.vibe.harness.runtime.capabilities.models import (
    McpHostSourceConfiguration,
    McpHttpSourceConfiguration,
    McpRemoteToolDefinition,
    McpToolCallFailed,
    McpToolCatalog,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpCapabilityHost,
    McpOAuthRequiredError,
    McpSourceUnavailableError,
    McpToolCallRequest,
)
from mistralai.vibe.harness.runtime.errors import ToolNameCollisionError
from mistralai.vibe.harness.runtime.hosts.mcp import (
    McpClientInfo,
    build_mcp_tool_call_result,
)

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    McpHostSourceConfiguration as ApiMcpHostSource,
    McpHttpSourceConfiguration as ApiMcpHttpSource,
)
from mistralai_vibe_local_harness.vibe import (
    MCP_DISCOVERY_PENDING,
    MCPDescriptorCachePolicy,
    MCPHTTPTransportPolicy,
    MCPRouteSnapshot,
    ResolvedMCPCatalog,
)
from mistralai_vibe_local_harness.vibe._mcp_cache import MCPDescriptorCache
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCP_DESCRIPTOR_CACHE_FORMAT_VERSION,
    MCPAuthorizationRequiredSignal,
    MCPDescriptorCacheKey,
    MCPNormalizedResult,
    MCPRemoteToolDescriptor,
    MCPRuntimeFailure,
    MCPSourceState,
    MCPToolGroup,
)
from mistralai_vibe_local_harness.vibe._mcp_naming import (
    _group_names,
    build_route_snapshot,
    mcp_tool_config_name,
)
from mistralai_vibe_local_harness.vibe._mcp_runtime import MCPRuntime
from mistralai_vibe_local_harness.vibe._provided_tool_actions import (
    format_before_call_failure,
)
from vibe.app_server import _session_backend_port as port, _target_mcp_http as http_mod
from vibe.app_server._mcp_naming import NAMING_VERSION
from vibe.core.utils.matching import harness_mcp_server_prefix, namespace_excluded

if TYPE_CHECKING:
    from mistralai.vibe.harness.app_server.session import (
        McpSourceConfiguration as AgentMcpSource,
    )
    from mistralai.vibe.harness.runtime.capabilities.models import (
        McpSourceConfiguration,
        McpToolCallResult,
    )
    from mistralai.vibe.harness.runtime.http_pool import HttpTransportPool

    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        McpSourceConfiguration as ApiMcpSource,
    )
    from mistralai_vibe_local_harness.session_protocol import JsonObject
    from mistralai_vibe_local_harness.vibe import (
        ClientCertificate as HarnessClientCertificate,
        HttpTransportPool as HarnessHttpTransportPool,
        MCPClientInfo,
        MCPDiscoveryFlights as HarnessMCPDiscoveryFlights,
        MCPStdioPool as HarnessMCPStdioPool,
    )
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPCallAdmit,
        MCPReadAdmit,
        MCPToolDescriptor,
        ResolvedMCPServerConfig,
    )
    from vibe.app_server._http_pool import TargetHttpTransportPool
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext


_UNVERIFIED_NAMESPACE_ERROR = "Cannot verify hook namespace for this MCP server"
_HTTP = http_mod.HTTP_TRANSPORTS
_PORT_FIELDS = tuple(f.name for f in fields(port.ResolvedMCPServerConfig))
_Status = Literal["disabled", "needs_auth", "unavailable", "enabled", "connected"]


@dataclass(frozen=True, slots=True)
class _HttpState:
    source: MCPSourceState
    instructions: str | None = None
    cache_key: MCPDescriptorCacheKey | None = None
    fetched_at: float = 0.0
    refresh_due: bool = False

    @property
    def pending(self) -> bool:
        return (
            self.source.status == "unavailable"
            and self.source.error == MCP_DISCOVERY_PENDING
        )


@dataclass(frozen=True, slots=True)
class _MCPRuntimeConfig:
    authorization_provider: port.MCPAuthorizationProvider
    principal_scope: str
    cache_root: str
    enable_system_trust_store: bool
    client_certificate: HarnessClientCertificate | None
    user_agent: str | None
    client_info: MCPClientInfo | None
    http_transport_pool: HarnessHttpTransportPool | None
    stdio_pool: Callable[[], HarnessMCPStdioPool] | HarnessMCPStdioPool | None
    discovery_flights: HarnessMCPDiscoveryFlights | None


class TargetSessionMCP(McpCapabilityHost):
    def __init__(
        self,
        context: UnifiedSessionContext,
        session_id: str,
        *,
        http_transport_pool: TargetHttpTransportPool | None = None,
        allow_legacy_host_fallback: bool = False,
    ) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _harness_mcp_catalog,  # pyright: ignore[reportPrivateUsage]
            _HarnessMCPAuthorizationProviderAdapter,  # pyright: ignore[reportPrivateUsage]
            _mcp_session_folder,  # pyright: ignore[reportPrivateUsage]
            _mcp_stdio_defaults,
            _mcp_tool_filter,  # pyright: ignore[reportPrivateUsage]
        )

        self._config: _MCPRuntimeConfig | None = _MCPRuntimeConfig(
            authorization_provider=context.mcp_authorization_provider,
            principal_scope=context.mcp_principal_scope,
            cache_root=context.mcp_cache_root,
            enable_system_trust_store=context.mcp_enable_system_trust_store,
            client_certificate=context.mcp_client_certificate,
            user_agent=context.mcp_user_agent,
            client_info=context.mcp_client_info,
            http_transport_pool=context.http_transport_pool,
            stdio_pool=context.mcp_stdio_pool,
            discovery_flights=context.mcp_discovery_flights,
        )
        self._initial_port_catalog: port.ResolvedMCPCatalog | None = context.mcp_catalog
        self._session_id = session_id
        self.authorization_adapter = _HarnessMCPAuthorizationProviderAdapter(
            context.mcp_authorization_provider,
            principal_scope=context.mcp_principal_scope,
        )
        self.authorization_adapter.update_plugin_server_names(context.mcp_catalog)
        self._catalog = _harness_mcp_catalog(
            context.mcp_catalog,
            _mcp_tool_filter(context.config_orchestrator.config),
            stdio=_mcp_stdio_defaults(context),
            session_folder=_mcp_session_folder(context),
        )
        self.on_auth_required: (
            Callable[[MCPAuthorizationRequiredSignal], None] | None
        ) = None
        info = context.mcp_client_info
        self._http_host: http_mod.TargetHttpMcpHost | None = http_mod.TargetHttpMcpHost(
            authorization_provider=context.mcp_authorization_provider,
            session_id=session_id,
            user_agent=context.mcp_user_agent,
            client_info=info and McpClientInfo(info.name, info.version),
            http_transport_pool=cast("HttpTransportPool | None", http_transport_pool),
            on_auth_required=self._on_runtime_event,
        )
        self._http_servers: dict[str, port.ResolvedMCPServerConfig] = {
            s.name: _with_filter_exclusion(s, self._catalog.tool_filter)
            for s in context.mcp_catalog.servers
            if s.transport in _HTTP
        }
        self._http_states: dict[str, _HttpState] = {}
        self._http_cache: MCPDescriptorCache | None = None
        self._http_generation_seq = 0
        self._http_generations: dict[str, int] = {}
        self._http_auth_locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self._http_cache_lock = asyncio.Lock()
        self._inflight_http_fetches: dict[
            tuple[str, str, int], asyncio.Task[McpToolCatalog]
        ] = {}
        self._sync_http_host()
        self._runtime: MCPRuntime | None = None
        self._provided_names = context.provided_names
        self._assigned_namespaces: dict[str, str] = {}
        self._core_servers: frozenset[str] = frozenset()
        self._http_urls: dict[str, str] = {}
        self._allow_legacy_host_fallback = allow_legacy_host_fallback
        self._legacy_host_servers: set[str] = set()
        self._track_http_urls(self._catalog.servers)
        self._verified_servers: set[str] | None = None
        self._lock = asyncio.Lock()
        self._configured = False

    def _ensure_stdio_runtime(self) -> MCPRuntime:
        if self._runtime is not None:
            return self._runtime
        if (config := self._config) is None:
            raise RuntimeError("TargetSessionMCP has no runtime configuration")
        from vibe.app_server._unified_harness_backend_adapter import (
            _MCP_DESCRIPTOR_REFRESH_AFTER_S,  # pyright: ignore[reportPrivateUsage]
        )

        stdio_pool = config.stdio_pool
        self._runtime = MCPRuntime(
            cache_root=Path(config.cache_root),
            cache_policy=MCPDescriptorCachePolicy(
                refresh_after_s=_MCP_DESCRIPTOR_REFRESH_AFTER_S
            ),
            http_transport_policy=MCPHTTPTransportPolicy(
                enable_system_trust_store=config.enable_system_trust_store,
                client_certificate=config.client_certificate,
                user_agent=config.user_agent,
                client_info=config.client_info,
                http_transport_pool=config.http_transport_pool,
            ),
            authorization_provider=self.authorization_adapter,
            stdio_pool=stdio_pool() if callable(stdio_pool) else stdio_pool,
            stdio_client_info=config.client_info,
            event_sink=self._on_runtime_event,
            principal_scope=config.principal_scope,
            discovery_flights=config.discovery_flights,
            session_id=self._session_id,
        )
        return self._runtime

    def _on_runtime_event(self, event: object) -> None:
        if isinstance(event, http_mod.TargetMcpAuthRequiredSignal):
            event = MCPAuthorizationRequiredSignal(
                event.server_name,
                event.reason,
                event.descriptor_revision,
                event.observed_connection_revision,
            )
        if (
            isinstance(event, MCPAuthorizationRequiredSignal)
            and self.on_auth_required is not None
        ):
            self.on_auth_required(event)

    @property
    def discovery_due(self) -> bool:
        return bool(self._runtime and self._runtime.discovery_due) or any(
            st.refresh_due or st.pending for st in self._http_states.values()
        )

    @property
    def failing_servers(self) -> frozenset[str]:
        stdio = self._runtime.failing_servers if self._runtime else frozenset()
        return stdio | frozenset(
            n
            for n, st in self._http_states.items()
            if st.source.status == "unavailable" and not st.pending
        )

    def restore_namespaces(
        self,
        *,
        saved_pins: Mapping[str, str],
        saved_mcps: Mapping[str, str],
        unreadable: bool,
        http_urls: Mapping[str, str] | None = None,
        legacy_host_servers: Iterable[str] = (),
    ) -> None:
        """Seed pinned namespaces from ``target/pins.json`` and saved target config.

        When ``pins.json`` was unreadable, only servers present in saved target
        config are verified; other servers are kept out of target config and
        refused at MCP App admission so a missing pin cannot silently rename a
        server past a deny hook.
        """
        self._assigned_namespaces.update({**saved_pins, **saved_mcps})
        for name, url in (http_urls or {}).items():
            if url:
                self._http_urls.setdefault(name, url)
        self._legacy_host_servers.update(name for name in legacy_host_servers if name)
        self._verified_servers = set(saved_mcps) if unreadable else None
        if self._configured:
            self._register_names(self._merged_snapshot())

    def mark_legacy_host_server(self, name: str) -> None:
        self._legacy_host_servers.add(name)

    def match_legacy_host_collision(self, exc: BaseException) -> str | None:
        if not (
            self._allow_legacy_host_fallback and isinstance(exc, ToolNameCollisionError)
        ):
            return None
        msg = str(exc)
        for name, srv in self._http_servers.items():
            ns = self._assigned_namespaces.get(name)
            if name in self._legacy_host_servers or not (srv.url and ns):
                continue
            if msg.startswith(
                f"tool namespace {ns!r} cannot hold tools of "
                f"host source {name!r} and of http source {srv.url!r}:"
            ):
                return name
        return None

    def assigned_namespaces(self) -> dict[str, str]:
        self._namespaces()
        return dict(self._assigned_namespaces)

    @property
    def namespaces_verified(self) -> bool:
        return self._verified_servers is None

    def is_namespace_verified(self, server_name: str) -> bool:
        return self._verified_servers is None or server_name in self._verified_servers

    def note_core_servers(self, server_names: Iterable[str]) -> None:
        self._core_servers = frozenset(server_names)

    def http_relist_fingerprints(self) -> dict[str, tuple[object, ...]]:
        f = self._catalog.tool_filter
        tf = (tuple(f.enabled_globs), tuple(f.disabled_globs)) if f else None
        return {
            n: (
                s.authorization.descriptor_revision,
                s.prompt,
                tf,
                st.fetched_at if (st := self._http_states.get(n)) else 0.0,
            )
            for n, s in self._http_servers.items()
            if not s.disabled
        }

    @property
    def verified_servers(self) -> frozenset[str]:
        return (
            frozenset()
            if self._verified_servers is None
            else frozenset(self._verified_servers)
        )

    def retains_verified_servers(self, sources: Mapping[str, object]) -> bool:
        return (
            self._verified_servers is None or self._verified_servers <= sources.keys()
        )

    def _namespaces(self) -> dict[str, str]:
        # The local runtime's naming rule: servers whose names normalize alike
        # (`my-api`, `my_api`) each get a digest suffix instead of sharing one.
        # Named over every enabled server and pinned for the Session, so a
        # server keeps its namespace while a sibling is down, disabled, or
        # removed across reloads, resumes, and forks.
        enabled = [s for s in self._catalog.servers if not s.disabled]
        if self._verified_servers is not None:
            return {
                s.name: self._assigned_namespaces[s.name]
                for s in enabled
                if s.name in self._verified_servers
                and s.name in self._assigned_namespaces
            }
        unpinned = [s for s in enabled if s.name not in self._assigned_namespaces]
        if unpinned:
            self._assigned_namespaces.update(
                _group_names(unpinned, claimed=set(self._assigned_namespaces.values()))
            )
        return {s.name: self._assigned_namespaces[s.name] for s in enabled}

    def _sources[T](
        self, cls: Callable[..., T], http_cls: Callable[..., T]
    ) -> dict[str, T]:
        namespaces = self._namespaces()
        self._track_http_urls(self._catalog.servers)
        return {
            s.name: cls(
                id=s.name,
                name=s.name,
                namespace=namespace,
                source_ref=s.name,
                disabled_tools=sorted(s.disabled_tools),
                startup_timeout_seconds=s.startup_timeout_s,
                tool_timeout_seconds=s.tool_timeout_s,
            )
            if s.transport not in _HTTP or s.name in self._legacy_host_servers
            else http_cls(**_http_source_kwargs(s, namespace))
            for s in self._catalog.servers
            if (
                not s.disabled
                and not self._needs_sign_in(s.name)
                and (s.transport not in _HTTP or s.url)
                and (namespace := namespaces.get(s.name)) is not None
            )
        }

    def sources(self) -> dict[str, AgentMcpSource]:
        return self._sources(AgentMcpHostSource, AgentMcpHttpSource)

    def api_sources(self, *, retain: Iterable[str] = ()) -> dict[str, ApiMcpSource]:
        sources: dict[str, ApiMcpSource] = dict(
            self._sources(ApiMcpHostSource, ApiMcpHttpSource)
        )
        for name in retain:
            if name in sources:
                continue
            namespace = self._assigned_namespaces.get(name)
            if namespace is None:
                continue
            if (url := self._http_urls.get(name)) and (
                name not in self._legacy_host_servers
            ):
                sources[name] = ApiMcpHttpSource(
                    id=name,
                    name=name,
                    namespace=namespace,
                    url=url,
                    auth_header_env_vars={},
                )
                continue
            sources[name] = ApiMcpHostSource(
                id=name, name=name, namespace=namespace, source_ref=name
            )
        return sources

    async def read(self) -> MCPRouteSnapshot:
        async with self._lock:
            await self._ensure_configured_locked()
            return self._align_snapshot(self._merged_snapshot())

    async def reconfigure(
        self,
        configuration: ResolvedMCPCatalog,
        *,
        force_remote_discovery: bool,
        cached_only: bool = False,
        port_catalog: port.ResolvedMCPCatalog | None = None,
    ) -> MCPRouteSnapshot:
        async with self._lock:
            if cached_only:
                return await self._reconfigure_locked(
                    configuration, force_remote_discovery, True, port_catalog
                )
            due, rt, stdio = await self._prepare_reconfigure_locked(
                configuration, force_remote_discovery, port_catalog
            )
        coros: list[Any] = [
            self._fetch_http_catalog(s, swallow=True, generation=gen) for s, gen in due
        ]
        if rt is not None:
            coros.append(
                rt.reconfigure(
                    replace(configuration, servers=stdio),
                    force_remote_discovery=force_remote_discovery,
                    push_to_core=False,
                    cached_only=False,
                )
            )
        if coros:
            await asyncio.gather(*coros)
        async with self._lock:
            return self._finish_snapshot()

    async def _prepare_reconfigure_locked(
        self,
        configuration: ResolvedMCPCatalog,
        force_remote_discovery: bool,
        port_catalog: port.ResolvedMCPCatalog | None,
    ) -> tuple[
        list[tuple[port.ResolvedMCPServerConfig, int]],
        MCPRuntime | None,
        tuple[ResolvedMCPServerConfig, ...],
    ]:
        self._catalog = _catalog_with_filter_exclusions(configuration)
        self._track_http_urls(self._catalog.servers)
        stdio = tuple(s for s in self._catalog.servers if s.transport not in _HTTP)
        scope = self._config.principal_scope if self._config else ""
        prev_servers = self._http_servers
        self._http_servers = {
            s.name: _with_filter_exclusion(
                s
                if isinstance(s, port.ResolvedMCPServerConfig)
                else _to_port_http_server(s, prev_servers.get(s.name), scope),
                self._catalog.tool_filter,
            )
            for s in (port_catalog or self._catalog).servers
            if s.transport in _HTTP
        }
        self._sync_http_host()
        due_servers = await self._prepare_http_states(
            self._http_servers.values(),
            force=force_remote_discovery,
            prev_servers=prev_servers,
        )
        rt = self._ensure_stdio_runtime() if stdio else self._runtime
        self._initial_port_catalog = None
        self._configured = True
        due = [(s, self._http_generation_for(s.name)) for s in due_servers]
        return due, rt, stdio

    async def _reconfigure_locked(
        self,
        configuration: ResolvedMCPCatalog,
        force_remote_discovery: bool,
        cached_only: bool,
        port_catalog: port.ResolvedMCPCatalog | None,
    ) -> MCPRouteSnapshot:
        _, rt, stdio = await self._prepare_reconfigure_locked(
            configuration, force_remote_discovery, port_catalog
        )
        if rt is not None:
            await rt.reconfigure(
                replace(configuration, servers=stdio),
                force_remote_discovery=force_remote_discovery,
                push_to_core=False,
                cached_only=cached_only,
            )
        return self._finish_snapshot()

    async def discover_pending(self, *, refresh: bool = True) -> MCPRouteSnapshot:
        async with self._lock:
            await self._ensure_configured_locked()
            due = [
                (srv, self._http_generation_for(n))
                for n, srv in self._http_servers.items()
                if not srv.disabled
                and (st := self._http_states.get(n))
                and (st.pending or (refresh and st.refresh_due))
            ]
            runtime = self._runtime
        coros: list[Any] = [
            self._fetch_http_catalog(srv, swallow=True, generation=gen)
            for srv, gen in due
        ]
        if runtime is not None:
            coros.append(runtime.discover_pending(refresh=refresh, push_to_core=False))
        if coros:
            await asyncio.gather(*coros)
        async with self._lock:
            return self._finish_snapshot()

    def _auth_change_target(
        self, name: str, cur: port.ResolvedMCPServerConfig
    ) -> port.ResolvedMCPServerConfig | None:
        live = self._http_servers.get(name)
        if (
            live is not None
            and not live.disabled
            and live.url == cur.url
            and live.authorization.server_fingerprint
            == cur.authorization.server_fingerprint
            and live.authorization.descriptor_revision
            == cur.authorization.descriptor_revision
        ):
            return live
        return None

    async def authorization_changed(
        self, *, name: str, descriptor_revision: str
    ) -> MCPRouteSnapshot:
        runtime: MCPRuntime | None = None
        srv: port.ResolvedMCPServerConfig | None = None
        gen = 0
        async with self._http_auth_lock(name):
            cur: port.ResolvedMCPServerConfig | None = None
            auth_ref: port.MCPAuthorizationRef | None = None
            provider: port.MCPAuthorizationProvider | None = None
            async with self._lock:
                await self._ensure_configured_locked()
                cur = self._http_servers.get(name)
                if cur is None:
                    runtime = self._stdio(name)
                else:
                    auth_ref = replace(
                        cur.authorization, descriptor_revision=descriptor_revision
                    )
                    if cur.disabled or self._config is None:
                        updated = replace(cur, authorization=auth_ref)
                        self._http_servers[name] = updated
                        self._bump_http_generation(name)
                        self._sync_http_host()
                        if updated.disabled:
                            self._http_states[name] = _hs(updated, "disabled")
                        return self._finish_snapshot()
                    provider = self._config.authorization_provider
            if runtime is None:
                assert cur is not None and auth_ref is not None and provider is not None
                try:
                    auth = await provider.resolve(auth_ref)
                except Exception:
                    async with self._lock:
                        if self._auth_change_target(name, cur) is None:
                            return self._finish_snapshot()
                    raise
                async with self._lock:
                    live = self._auth_change_target(name, cur)
                    if live is None:
                        return self._finish_snapshot()
                    if auth.descriptor_revision != descriptor_revision:
                        raise MCPRuntimeFailure(
                            "mcp_stale_authorization",
                            "MCP authorization descriptor revision is stale",
                        )
                    srv = replace(
                        live,
                        authorization=replace(
                            live.authorization, descriptor_revision=descriptor_revision
                        ),
                    )
                    self._http_servers[name] = srv
                    gen = self._bump_http_generation(name)
                    self._sync_http_host()
                    if isinstance(auth, port.MCPAuthorizationRequired):
                        self._http_states[name] = _hs(
                            srv, "needs_auth", key=_http_cache_key(srv)
                        )
                        self._on_runtime_event(
                            MCPAuthorizationRequiredSignal(
                                name,
                                auth.reason,
                                descriptor_revision,
                                auth.observed_connection_revision,
                            )
                        )
                        return self._finish_snapshot()
        if runtime is not None:
            await runtime.authorization_changed(
                name=name, descriptor_revision=descriptor_revision
            )
            async with self._lock:
                return self._finish_snapshot()
        assert srv is not None
        await self._fetch_http_catalog(srv, swallow=True, generation=gen)
        async with self._lock:
            return self._finish_snapshot()

    def _suspend_catalog_server(self, name: str, tool_name: str | None) -> None:
        self._catalog = replace(
            self._catalog,
            servers=tuple(
                (
                    replace(s, disabled=True)
                    if tool_name is None
                    else replace(s, disabled_tools=s.disabled_tools | {tool_name})
                )
                if s.name == name
                else s
                for s in self._catalog.servers
            ),
        )

    async def suspend(self, *, name: str, tool_name: str | None) -> MCPRouteSnapshot:
        async with self._lock:
            await self._ensure_configured_locked()
            if (cur := self._http_servers.get(name)) is not None:
                if self._http_host is not None:
                    self._http_host.suspend(name, tool_name)
                srv = (
                    replace(cur, disabled=True)
                    if tool_name is None
                    else replace(cur, disabled_tools=cur.disabled_tools | {tool_name})
                )
                self._http_servers[name] = srv
                self._bump_http_generation(name)
                self._suspend_catalog_server(name, tool_name)
                if tool_name is None:
                    self._http_states[name] = _hs(srv, "disabled")
                return self._finish_snapshot()
            runtime = self._stdio(name)
        await runtime.suspend(name=name, tool_name=tool_name)
        async with self._lock:
            self._suspend_catalog_server(name, tool_name)
            return self._finish_snapshot()

    async def server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
        async with self._lock:
            await self._ensure_configured_locked()
            srv = self._http_servers.get(server_name)
            gen = self._http_generation_for(server_name)
            st = self._http_states.get(server_name) if srv is not None else None
            pending = bool(st and st.pending)
            runtime = self._runtime
        if srv is not None:
            if pending:
                await self._fetch_http_catalog(srv, swallow=True, generation=gen)
            async with self._lock:
                tools = tuple(
                    t
                    for t in self._merged_snapshot().tools
                    if t.server_name == server_name
                )
                return _align_descriptors(tools, self._namespaces())
        if runtime is None:
            return ()
        stdio_tools = await runtime.server_tools(server_name)
        async with self._lock:
            return _align_descriptors(stdio_tools, self._namespaces())

    async def read_resource(
        self, *, server_name: str, uri: str, admit: MCPReadAdmit
    ) -> JsonObject:
        host: http_mod.TargetHttpMcpHost | None = None
        srv: port.ResolvedMCPServerConfig | None = None
        http_source: McpHttpSourceConfiguration | None = None
        stdio_runtime: MCPRuntime | None = None
        async with self._lock:
            await self._ensure_configured_locked()
            if server_name in self._http_servers:
                host, srv = self._ready_http(server_name)
                http_source = self._http_source_for(srv)
            else:
                stdio_runtime = self._stdio(server_name)
        if stdio_runtime is not None:
            return await stdio_runtime.read_resource(
                server_name=server_name, uri=uri, admit=admit
            )
        assert host is not None and srv is not None and http_source is not None
        admit(cast(Any, srv))
        if not uri.strip():
            raise MCPRuntimeFailure(
                "mcp_call_failed", "MCP resource URI must not be empty"
            )
        res = await self._run_http(host.read_resource(http_source, uri))
        out: dict[str, Any] = {"contents": [dict(i) for i in res.contents]}
        if res.meta is not None:
            out["_meta"] = dict(res.meta)
        return cast("JsonObject", out)

    async def call_server_tool(
        self,
        *,
        server_name: str,
        remote_name: str,
        arguments: dict[str, Any],
        admit: MCPCallAdmit,
    ) -> MCPNormalizedResult:
        host: http_mod.TargetHttpMcpHost | None = None
        srv: port.ResolvedMCPServerConfig | None = None
        aligned_listed: MCPToolDescriptor | None = None
        req: McpToolCallRequest | None = None
        stdio_runtime: MCPRuntime | None = None
        async with self._lock:
            await self._ensure_configured_locked()
            if server_name in self._http_servers:
                host, srv = self._ready_http(server_name)
                listed = next(
                    (
                        t
                        for t in self._merged_snapshot().tools
                        if t.server_name == server_name and t.remote_name == remote_name
                    ),
                    None,
                )
                if listed is None:
                    raise MCPRuntimeFailure(
                        "mcp_unknown_tool",
                        f"Tool {remote_name!r} is not listed on MCP server {server_name!r}",
                    )
                aligned_listed = _align_descriptors((listed,), self._namespaces())[0]
                req = McpToolCallRequest(
                    action_id=f"mcp-app-{server_name}",
                    turn_id="mcp-app",
                    call_id=f"mcp-app-{server_name}-{remote_name}",
                    source=self._http_source_for(srv),
                    remote_tool_name=remote_name,
                    arguments=dict(arguments),
                )
            else:
                stdio_runtime = self._stdio(server_name)
        if stdio_runtime is not None:
            return await stdio_runtime.call_server_tool(
                server_name=server_name,
                remote_name=remote_name,
                arguments=arguments,
                admit=admit,
            )
        assert (
            host is not None
            and srv is not None
            and aligned_listed is not None
            and req is not None
        )
        admit(cast(Any, srv), aligned_listed)
        res = await self._run_http(host.call_tool(req))
        content = tuple(
            b.model_dump(mode="json", by_alias=True, exclude_none=True)
            for b in res.content
        )
        if isinstance(res, McpToolCallFailed):
            fb = ({"type": "text", "text": res.message},) if res.message else ()
            return MCPNormalizedResult(
                content or fb, res.structured_content, None, True
            )
        meta = dict(res.metadata) if res.metadata else None
        return MCPNormalizedResult(content, res.structured_content, meta, False)

    def _align_snapshot(self, snapshot: MCPRouteSnapshot) -> MCPRouteSnapshot:
        namespaces = self._namespaces()
        if not namespaces and self._verified_servers is None:
            return snapshot
        groups = tuple(
            MCPToolGroup(
                name=namespaces.get(group.tools[0].server_name, group.name)
                if group.tools
                else group.name,
                description=group.description,
                tools=_align_descriptors(group.tools, namespaces),
            )
            for group in snapshot.groups
            if not group.tools or self.is_namespace_verified(group.tools[0].server_name)
        )
        sources = (
            snapshot.sources
            if self._verified_servers is None
            else tuple(
                replace(
                    source,
                    status="unavailable",
                    descriptors=(),
                    error=_UNVERIFIED_NAMESPACE_ERROR,
                )
                if source.status != "disabled"
                and not self.is_namespace_verified(source.name)
                else source
                for source in snapshot.sources
            )
        )
        tools = _align_descriptors(
            tuple(
                t for t in snapshot.tools if self.is_namespace_verified(t.server_name)
            ),
            namespaces,
        )
        return replace(snapshot, groups=groups, sources=sources, tools=tools)

    async def list_tools(self, source: McpSourceConfiguration) -> McpToolCatalog:
        name = _server_name(source)
        is_http = isinstance(source, McpHttpSourceConfiguration)
        async with self._lock:
            if not self.is_namespace_verified(name):
                raise McpSourceUnavailableError(
                    f"MCP server {name!r} is unavailable ({_UNVERIFIED_NAMESPACE_ERROR})"
                )
            await self._ensure_configured_locked()
            state = self._state(name)
            server = self._http_servers.get(name)
            is_http = is_http or server is not None
            if (server is None) if is_http else (state is None):
                if name in self._core_servers and name in self._assigned_namespaces:
                    # Retained placeholder for a server removed from config while
                    # pin storage is degraded: offer no tools without triggering
                    # unavailable notices or background probe retries.
                    return McpToolCatalog()
                raise McpSourceUnavailableError(
                    f"MCP server {name!r} is not configured"
                )
            if state is not None and state.status in {"disabled", "needs_auth"}:
                # As on a local Session, a disabled server or one waiting for sign-in
                # offers no tools and tells the model nothing; disabled servers can
                # stay in Core's saved config as namespace placeholders while pin
                # storage is degraded.
                return McpToolCatalog()
            if is_http:
                assert server is not None
                if not isinstance(source, McpHttpSourceConfiguration):
                    source = self._http_source_for(server)
                gen = self._http_generation_for(name)
            else:
                assert state is not None
                if state.status not in {"connected", "enabled"}:
                    raise McpSourceUnavailableError(
                        f"MCP server {name!r} is unavailable ({state.error or state.status})"
                    )
                group = next(
                    (
                        g
                        for g in (
                            self._runtime.snapshot.groups if self._runtime else ()
                        )
                        if g.tools and g.tools[0].server_name == name
                    ),
                    None,
                )
                if group is None:
                    return McpToolCatalog()
                return McpToolCatalog(
                    tools=[
                        McpRemoteToolDefinition.model_validate({
                            "name": t.programmatic_name,
                            "description": t.description,
                            "inputSchema": t.input_schema,
                            "outputSchema": t.output_schema,
                            "annotations": t.annotations,
                            "_meta": t.meta,
                        })
                        for t in group.tools
                    ],
                    instructions=group.description,
                )
        assert server is not None and isinstance(source, McpHttpSourceConfiguration)
        catalog = await self._fetch_http_catalog(server, source, generation=gen)
        async with self._lock:
            self._register_names(self._merged_snapshot())
        return catalog

    async def call_tool(self, request: McpToolCallRequest) -> McpToolCallResult:
        name = _server_name(request.source)
        is_http = isinstance(request.source, McpHttpSourceConfiguration)
        http_host: http_mod.TargetHttpMcpHost | None = None
        runtime: MCPRuntime | None = None
        route = None
        async with self._lock:
            if not self.is_namespace_verified(name):
                raise McpSourceUnavailableError(
                    f"MCP server {name!r} is unavailable ({_UNVERIFIED_NAMESPACE_ERROR})"
                )
            await self._ensure_configured_locked()
            state = self._state(name)
            server = self._http_servers.get(name)
            if is_http or server is not None:
                http_host = self._http_host
                if server is None or http_host is None:
                    raise McpSourceUnavailableError(
                        f"MCP server {name!r} is not configured"
                    )
                if server.disabled or (
                    state is not None and state.status == "disabled"
                ):
                    raise McpSourceUnavailableError(
                        f"MCP server {name!r} is unavailable (disabled)"
                    )
                route = next(
                    (
                        r
                        for r in self._merged_snapshot().routes.values()
                        if r.descriptor.server_name == name
                        and r.descriptor.remote_name == request.remote_tool_name
                    ),
                    None,
                )
                if route is None:
                    raise McpSourceUnavailableError(
                        f"MCP server {name!r} has no tool {request.remote_tool_name!r}"
                    )
                if not is_http:
                    src = self._http_source_for(server)
                    request = request.model_copy(update={"source": src})
            else:
                runtime = self._runtime
                if state is None or runtime is None:
                    raise McpSourceUnavailableError(
                        f"MCP server {name!r} is not configured"
                    )
                if state.status == "disabled":
                    raise McpSourceUnavailableError(
                        f"MCP server {name!r} is unavailable (disabled)"
                    )
                route = next(
                    (
                        r
                        for r in runtime.snapshot.routes.values()
                        if r.descriptor.server_name == name
                        and r.tool_name == request.remote_tool_name
                    ),
                    None,
                )
                if route is None:
                    raise McpSourceUnavailableError(
                        f"MCP server {name!r} has no tool {request.remote_tool_name!r}"
                    )
        if http_host is not None:
            return await http_host.call_tool(request)
        assert runtime is not None and route is not None
        try:
            result = await runtime.execute(
                group_name=route.group_name,
                tool_name=route.tool_name,
                arguments=dict(request.arguments),
            )
        except MCPRuntimeFailure as exc:
            if exc.code == "mcp_authorization_required":
                raise McpOAuthRequiredError(str(exc)) from exc
            raise McpSourceUnavailableError(format_before_call_failure(exc)) from exc
        return to_mcp_tool_call_result(result)

    async def aclose(self) -> None:
        tasks = list(self._inflight_http_fetches.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._runtime is not None:
            await self._runtime.aclose()

    def _state(self, name: str) -> MCPSourceState | None:
        if (st := self._http_states.get(name)) is not None:
            return st.source
        if self._runtime is None:
            return None
        return next((s for s in self._runtime.snapshot.sources if s.name == name), None)

    def _needs_sign_in(self, name: str) -> bool:
        # Left out of the sources, as a disabled server is: a source listed
        # with no tools after a notice would read as recovered to the runtime.
        state = self._state(name)
        return state is not None and state.status == "needs_auth"

    async def _ensure_configured_locked(self) -> None:
        if not self._configured:
            await self._reconfigure_locked(
                self._catalog, False, True, self._initial_port_catalog
            )

    async def _discover(self) -> None:
        async with self._lock:
            await self._ensure_configured_locked()

    def _register_names(self, snapshot: MCPRouteSnapshot) -> None:
        namespaces = self._namespaces()
        names: dict[str, str] = {}
        for group in snapshot.groups:
            for tool in group.tools:
                namespace = namespaces.get(tool.server_name)
                if namespace is None:
                    continue
                published = mcp_tool_config_name(tool.server_name, tool.remote_name)
                names[f"{namespace}.{tool.programmatic_name}"] = published
        self._provided_names.register("target_mcp", names)

    def _finish_snapshot(self) -> MCPRouteSnapshot:
        snapshot = self._merged_snapshot()
        self._register_names(snapshot)
        return self._align_snapshot(snapshot)

    def _sync_http_host(self) -> None:
        if self._http_host is not None:
            self._http_host.configure(
                self._http_servers.values(), allowed_tools=self._allowed_http_tools
            )

    def _allowed_http_tools(
        self, server_name: str, remote_names: Sequence[str]
    ) -> set[str]:
        srv = self._http_servers.get(server_name)
        if srv is None or srv.disabled or not remote_names:
            return set()
        if self._catalog.tool_filter is None:
            return {n for n in remote_names if n not in srv.disabled_tools}
        wanted = set(remote_names)
        return {
            d.remote_name
            for d in self._merged_snapshot(extra=(server_name, remote_names)).tools
            if d.server_name == server_name
            and d.remote_name in wanted
            and not d.user_disabled
        }

    def _track_http_urls(self, servers: Iterable[ResolvedMCPServerConfig]) -> None:
        for s in servers:
            if s.transport in _HTTP and s.url:
                self._http_urls[s.name] = s.url
            elif s.transport not in _HTTP:
                self._http_urls.pop(s.name, None)

    def _http_resolved(
        self, extra: tuple[str, Sequence[str]] | None
    ) -> list[tuple[Any, tuple[MCPRemoteToolDescriptor, ...]]]:
        extra_name, extra_names = extra or (None, ())
        resolved: list[tuple[Any, tuple[MCPRemoteToolDescriptor, ...]]] = []
        for n, s in self._http_servers.items():
            if s.disabled:
                continue
            st = self._http_states.get(n)
            active = st is not None and st.source.status in {"connected", "enabled"}
            if not active and n != extra_name:
                continue
            descs = st.source.descriptors if active and st is not None else ()
            if n == extra_name:
                known = {d.remote_name for d in descs}
                descs = (
                    *descs,
                    *(
                        MCPRemoteToolDescriptor(r)
                        for r in dict.fromkeys(extra_names)
                        if r not in known
                    ),
                )
            cfg = replace(s, prompt=s.prompt or (st.instructions if st else None))
            resolved.append((cfg, descs))
        return resolved

    def _merged_snapshot(
        self, *, extra: tuple[str, Sequence[str]] | None = None
    ) -> MCPRouteSnapshot:
        rev, rt = self._catalog.revision, self._runtime
        if not self._http_servers and not self._http_states and extra is None:
            return rt.snapshot if rt else MCPRouteSnapshot(rev, rev, (), {}, ())
        resolved = self._http_resolved(extra)
        http_sources = tuple(st.source for st in self._http_states.values())
        if rt is None:
            sources = http_sources
        else:
            st_snap = rt.snapshot
            stdio_by_name = {s.name: s for s in st_snap.sources}
            resolved.extend(
                (s, src.descriptors)
                for s in self._catalog.servers
                if s.transport not in _HTTP
                and not s.disabled
                and (src := stdio_by_name.get(s.name)) is not None
                and src.status in {"connected", "enabled"}
            )
            by_name = {s.name: s for s in (*st_snap.sources, *http_sources)}
            ordered = tuple(
                by_name.pop(s.name) for s in self._catalog.servers if s.name in by_name
            )
            sources = (*ordered, *by_name.values())
        return build_route_snapshot(
            catalog_revision=rev,
            resolved=resolved,
            sources=sources,
            tool_filter=self._catalog.tool_filter,
        )

    def _stdio(self, name: str) -> MCPRuntime:
        if self._runtime is None:
            raise MCPRuntimeFailure(
                "mcp_unknown_server", f"Unknown MCP server {name!r}"
            )
        return self._runtime

    def _ready_http(
        self, name: str
    ) -> tuple[http_mod.TargetHttpMcpHost, port.ResolvedMCPServerConfig]:
        if (st := self._state(name)) is not None and st.status == "needs_auth":
            msg = st.error or f"MCP server {name!r} requires authorization"
            raise MCPRuntimeFailure("mcp_authorization_required", msg)
        srv = self._http_servers.get(name)
        if srv is None or srv.disabled or not srv.url or self._http_host is None:
            raise MCPRuntimeFailure(
                "mcp_unknown_server", f"MCP server {name!r} is unavailable"
            )
        return self._http_host, srv

    async def _run_http[T](self, coro: Awaitable[T]) -> T:
        try:
            return await coro
        except McpOAuthRequiredError as exc:
            raise MCPRuntimeFailure("mcp_authorization_required", str(exc)) from exc
        except McpSourceUnavailableError as exc:
            raise MCPRuntimeFailure("mcp_call_failed", str(exc)) from exc

    def _http_source_for(
        self, srv: port.ResolvedMCPServerConfig
    ) -> McpHttpSourceConfiguration:
        if not srv.url:
            raise McpSourceUnavailableError(f"MCP server {srv.name!r} has no URL")
        ns = (
            self._namespaces().get(srv.name)
            or self._assigned_namespaces.get(srv.name)
            or srv.name
        )
        return McpHttpSourceConfiguration(**_http_source_kwargs(srv, ns))

    def _get_http_cache(self) -> tuple[MCPDescriptorCache, float] | None:
        if self._config is None:
            return None
        from vibe.app_server._unified_harness_backend_adapter import (
            _MCP_DESCRIPTOR_REFRESH_AFTER_S,  # pyright: ignore[reportPrivateUsage]
        )

        ttl = float(_MCP_DESCRIPTOR_REFRESH_AFTER_S)
        if self._http_cache is None:
            self._http_cache = MCPDescriptorCache(
                Path(self._config.cache_root),
                MCPDescriptorCachePolicy(refresh_after_s=ttl),
            )
        return self._http_cache, ttl

    def _http_generation_for(self, name: str) -> int:
        return self._http_generations.get(name, 0)

    def _bump_http_generation(self, name: str) -> int:
        self._http_generation_seq += 1
        self._http_generations[name] = self._http_generation_seq
        return self._http_generation_seq

    @asynccontextmanager
    async def _http_auth_lock(self, name: str) -> AsyncIterator[None]:
        entry = self._http_auth_locks.get(name)
        lock = entry[0] if entry is not None else asyncio.Lock()
        waiters = entry[1] if entry is not None else 0
        self._http_auth_locks[name] = (lock, waiters + 1)
        try:
            async with lock:
                yield
        finally:
            cur_lock, cur_waiters = self._http_auth_locks[name]
            if cur_waiters <= 1:
                self._http_auth_locks.pop(name, None)
            else:
                self._http_auth_locks[name] = (cur_lock, cur_waiters - 1)

    async def _prepare_http_states(
        self,
        servers: Iterable[port.ResolvedMCPServerConfig],
        *,
        force: bool,
        prev_servers: Mapping[str, port.ResolvedMCPServerConfig] | None = None,
    ) -> list[port.ResolvedMCPServerConfig]:
        now_dt = datetime.now(UTC)
        cache, ttl = self._get_http_cache() or (None, 0.0)
        prev_states = self._http_states
        states: dict[str, _HttpState] = {}
        due: list[port.ResolvedMCPServerConfig] = []
        for s in servers:
            if s.disabled or not s.url:
                st: _Status = "disabled" if s.disabled else "unavailable"
                err = None if s.disabled else "MCP HTTP server has no URL"
                states[s.name] = _hs(s, st, err=err)
                continue
            key, prev, ok = _http_cache_key(s), prev_states.get(s.name), _avail(s)
            match = None if force or not prev or prev.cache_key != key else prev
            if match and match.source.status == "needs_auth":
                states[s.name] = match
                continue
            hit = match if match and match.source.status == ok else None
            if hit is None and not force and cache is not None:
                if rec := await cache.read(key, source_name=s.name, now=now_dt):
                    hit = _hs(
                        s,
                        ok,
                        rec.descriptors,
                        key=key,
                        at=rec.discovered_at.timestamp(),
                    )
            state = (
                replace(hit, refresh_due=(now_dt.timestamp() - hit.fetched_at) >= ttl)
                if hit
                else _hs(s, "unavailable", err=MCP_DISCOVERY_PENDING, key=key)
            )
            states[s.name] = state
            if state.pending or state.refresh_due:
                due.append(s)
        self._http_states = states
        for name in set(self._http_generations) - set(states):
            self._http_generations.pop(name, None)
        for name, state in states.items():
            if (
                force
                or prev_states.get(name) != state
                or (
                    prev_servers is not None
                    and prev_servers.get(name) != self._http_servers.get(name)
                )
            ):
                self._bump_http_generation(name)
        return due

    async def _fetch_http_catalog(
        self,
        srv: port.ResolvedMCPServerConfig,
        source: McpHttpSourceConfiguration | None = None,
        *,
        swallow: bool = False,
        generation: int | None = None,
    ) -> McpToolCatalog:
        if self._http_host is None or (swallow and (srv.disabled or not srv.url)):
            if swallow:
                return McpToolCatalog()
            raise McpSourceUnavailableError(
                f"MCP server {srv.name!r} is not configured"
            )
        if source is not None and (not srv.url or source.url != srv.url):
            raise McpSourceUnavailableError(f"MCP server {srv.name!r} URL mismatch")
        http_host = self._http_host
        key = _http_cache_key(srv)
        gen = self._http_generation_for(srv.name) if generation is None else generation
        flight_key = (
            srv.name,
            f"{key.server_fingerprint}:{key.authorization_descriptor_revision}",
            gen,
        )
        task = self._inflight_http_fetches.get(flight_key)
        if task is None:
            http_source = source or self._http_source_for(srv)

            async def _run_flight() -> McpToolCatalog:
                cat = await http_host.list_unfiltered_tools(http_source)
                tools = tuple(
                    MCPRemoteToolDescriptor(
                        t.name,
                        t.description or "",
                        dict(t.input_schema),
                        None if t.output_schema is None else dict(t.output_schema),
                        t.model_extra.get("annotations") if t.model_extra else None,
                        t.meta,
                    )
                    for t in cat.tools
                )
                now = datetime.now(UTC)
                async with self._lock:
                    fresh = (
                        self._http_generation_for(srv.name) == gen
                        and self._http_servers.get(srv.name) == srv
                    )
                    if fresh:
                        self._http_states[srv.name] = _hs(
                            srv,
                            _avail(srv),
                            tools,
                            instr=cat.instructions,
                            key=key,
                            at=now.timestamp(),
                        )
                if fresh and (cached := self._get_http_cache()):
                    async with self._http_cache_lock:
                        if (
                            self._http_generation_for(srv.name) == gen
                            and self._http_servers.get(srv.name) == srv
                        ):
                            await cached[0].write(
                                key, source_name=srv.name, descriptors=tools, now=now
                            )
                return cat

            task = asyncio.create_task(_run_flight())
            self._inflight_http_fetches[flight_key] = task

            def _cleanup(
                done: asyncio.Task[McpToolCatalog], k: tuple[str, str, int] = flight_key
            ) -> None:
                if self._inflight_http_fetches.get(k) is done:
                    self._inflight_http_fetches.pop(k, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)
        try:
            cat = await asyncio.shield(task)
        except Exception as exc:
            is_auth = isinstance(exc, McpOAuthRequiredError)
            if is_auth or swallow:
                async with self._lock:
                    if (
                        self._http_generation_for(srv.name) == gen
                        and self._http_servers.get(srv.name) == srv
                    ):
                        st: _Status = "needs_auth" if is_auth else "unavailable"
                        self._http_states[srv.name] = _hs(
                            srv, st, err=str(exc), key=key
                        )
            if swallow:
                return McpToolCatalog()
            raise
        async with self._lock:
            return http_host.filter_catalog(srv, cat)


def _align_descriptors(
    tools: tuple[MCPToolDescriptor, ...], namespaces: Mapping[str, str]
) -> tuple[MCPToolDescriptor, ...]:
    return tuple(
        replace(tool, group_name=namespace)
        if (namespace := namespaces.get(tool.server_name)) is not None
        and namespace != tool.group_name
        else tool
        for tool in tools
    )


def _server_name(source: McpSourceConfiguration) -> str:
    if isinstance(source, McpHttpSourceConfiguration):
        return source.id
    if not isinstance(source, McpHostSourceConfiguration):
        raise ValueError(
            f"Vibe serves host and HTTP MCP sources only, not {source.transport!r}"
        )
    return source.source_ref


def to_mcp_tool_call_result(result: Any) -> McpToolCallResult:
    # Imported here, not at module level: importing the target Session store
    # must not load the MCP SDK (test_startup_imports).
    from mcp.types import CallToolResult

    return build_mcp_tool_call_result(
        CallToolResult.model_validate({
            "content": list(result.content),
            "structuredContent": result.structured_content,
            "isError": result.is_error,
            "_meta": result.meta,
        })
    )


def _http_source_kwargs(
    srv: ResolvedMCPServerConfig | port.ResolvedMCPServerConfig, namespace: str
) -> dict[str, Any]:
    assert srv.url
    return {
        "id": srv.name,
        "name": srv.name,
        "namespace": namespace,
        "url": srv.url,
        "auth_header_env_vars": {},
        "disabled_tools": sorted(srv.disabled_tools),
        "startup_timeout_seconds": srv.startup_timeout_s,
        "tool_timeout_seconds": srv.tool_timeout_s,
    }


def _hs(
    srv: port.ResolvedMCPServerConfig,
    status: _Status,
    tools: tuple[MCPRemoteToolDescriptor, ...] = (),
    *,
    err: str | None = None,
    instr: str | None = None,
    key: MCPDescriptorCacheKey | None = None,
    at: float = 0.0,
) -> _HttpState:
    src = MCPSourceState(
        srv.name, status, tools, srv.authorization.descriptor_revision, err
    )
    return _HttpState(src, instr, key, at)


def _avail(srv: port.ResolvedMCPServerConfig) -> Literal["enabled", "connected"]:
    return "connected" if srv.authorization.kind == "oauth" else "enabled"


def _http_cache_key(srv: port.ResolvedMCPServerConfig) -> MCPDescriptorCacheKey:
    a = srv.authorization
    raw = json.dumps(
        [srv.transport, srv.url, asdict(a)], sort_keys=True, separators=(",", ":")
    ).encode()
    return MCPDescriptorCacheKey(
        MCP_DESCRIPTOR_CACHE_FORMAT_VERSION,
        NAMING_VERSION,
        hashlib.sha256(raw).hexdigest(),
        a.descriptor_revision or "none",
    )


def _with_filter_exclusion[T: (port.ResolvedMCPServerConfig, ResolvedMCPServerConfig)](
    server: T, tool_filter: Any
) -> T:
    if (
        server.disabled
        or tool_filter is None
        or not namespace_excluded(
            harness_mcp_server_prefix(server.name),
            tool_filter.enabled_globs,
            tool_filter.disabled_globs,
        )
    ):
        return server
    return replace(server, disabled=True)


def _catalog_with_filter_exclusions(
    configuration: ResolvedMCPCatalog,
) -> ResolvedMCPCatalog:
    if configuration.tool_filter is None:
        return configuration
    return replace(
        configuration,
        servers=tuple(
            _with_filter_exclusion(server, configuration.tool_filter)
            for server in configuration.servers
        ),
    )


def _to_port_http_server(
    s: ResolvedMCPServerConfig, prev: port.ResolvedMCPServerConfig | None, scope: str
) -> port.ResolvedMCPServerConfig:
    a, pa = s.authorization, prev.authorization if prev else None
    auth = port.MCPAuthorizationRef(
        a.server_name,
        a.server_fingerprint,
        a.kind,
        a.descriptor_revision,
        owner=pa.owner if pa else "config",
        principal_scope=pa.principal_scope if pa else scope,
    )
    vals = {k: getattr(s, k) for k in _PORT_FIELDS if hasattr(s, k)}
    vals.update(authorization=auth, project_plugin=bool(prev and prev.project_plugin))
    return port.ResolvedMCPServerConfig(**vals)


__all__ = ["TargetSessionMCP", "to_mcp_tool_call_result"]
