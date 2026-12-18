from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mistralai.vibe.harness.app_server.session import (
    McpHostSourceConfiguration as AgentMcpHostSource,
)
from mistralai.vibe.harness.runtime.capabilities.models import (
    McpHostSourceConfiguration,
    McpRemoteToolDefinition,
    McpToolCatalog,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpCapabilityHost,
    McpOAuthRequiredError,
    McpSourceUnavailableError,
    McpToolCallRequest,
)
from mistralai.vibe.harness.runtime.hosts.mcp import build_mcp_tool_call_result

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    McpHostSourceConfiguration as ApiMcpHostSource,
)
from mistralai_vibe_local_harness.vibe import (
    MCPDescriptorCachePolicy,
    MCPHTTPTransportPolicy,
    MCPRouteSnapshot,
    ResolvedMCPCatalog,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPAuthorizationRequiredSignal,
    MCPRuntimeFailure,
    MCPToolGroup,
)
from mistralai_vibe_local_harness.vibe._mcp_naming import (
    _group_names,
    mcp_tool_config_name,
)
from mistralai_vibe_local_harness.vibe._mcp_runtime import MCPRuntime
from mistralai_vibe_local_harness.vibe._provided_tool_actions import (
    format_before_call_failure,
)

if TYPE_CHECKING:
    from mistralai.vibe.harness.app_server.session import (
        McpSourceConfiguration as AgentMcpSource,
    )
    from mistralai.vibe.harness.runtime.capabilities.models import (
        McpSourceConfiguration,
        McpToolCallResult,
    )

    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        McpSourceConfiguration as ApiMcpSource,
    )
    from mistralai_vibe_local_harness.session_protocol import JsonObject
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPCallAdmit,
        MCPNormalizedResult,
        MCPReadAdmit,
        MCPSourceState,
        MCPToolDescriptor,
    )
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext


_UNVERIFIED_NAMESPACE_ERROR = "Cannot verify hook namespace for this MCP server"


class TargetSessionMCP(McpCapabilityHost):
    def __init__(self, context: UnifiedSessionContext, session_id: str) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _MCP_DESCRIPTOR_REFRESH_AFTER_S,  # pyright: ignore[reportPrivateUsage]
            _harness_mcp_catalog,  # pyright: ignore[reportPrivateUsage]
            _HarnessMCPAuthorizationProviderAdapter,  # pyright: ignore[reportPrivateUsage]
            _mcp_session_folder,  # pyright: ignore[reportPrivateUsage]
            _mcp_tool_filter,  # pyright: ignore[reportPrivateUsage]
        )

        authorization = _HarnessMCPAuthorizationProviderAdapter(
            context.mcp_authorization_provider,
            principal_scope=context.mcp_principal_scope,
        )
        authorization.update_plugin_server_names(context.mcp_catalog)
        stdio_pool = context.mcp_stdio_pool
        self._catalog = _harness_mcp_catalog(
            context.mcp_catalog,
            _mcp_tool_filter(context.config_orchestrator.config),
            session_folder=_mcp_session_folder(context),
        )
        self.on_auth_required: (
            Callable[[MCPAuthorizationRequiredSignal], None] | None
        ) = None
        self._runtime = MCPRuntime(
            cache_root=Path(context.mcp_cache_root),
            cache_policy=MCPDescriptorCachePolicy(
                refresh_after_s=_MCP_DESCRIPTOR_REFRESH_AFTER_S
            ),
            http_transport_policy=MCPHTTPTransportPolicy(
                enable_system_trust_store=context.mcp_enable_system_trust_store,
                client_certificate=context.mcp_client_certificate,
                user_agent=context.mcp_user_agent,
                client_info=context.mcp_client_info,
                http_transport_pool=context.http_transport_pool,
            ),
            authorization_provider=authorization,
            stdio_pool=stdio_pool() if callable(stdio_pool) else stdio_pool,
            stdio_client_info=context.mcp_client_info,
            event_sink=self._on_runtime_event,
            principal_scope=context.mcp_principal_scope,
            discovery_flights=context.mcp_discovery_flights,
            session_id=session_id,
        )
        self._provided_names = context.provided_names
        self._assigned_namespaces: dict[str, str] = {}
        self._core_servers: frozenset[str] = frozenset()
        self._verified_servers: set[str] | None = None
        self._lock = asyncio.Lock()
        self._configured = False

    def _on_runtime_event(self, event: object) -> None:
        if (
            isinstance(event, MCPAuthorizationRequiredSignal)
            and self.on_auth_required is not None
        ):
            self.on_auth_required(event)

    @property
    def discovery_due(self) -> bool:
        return self._runtime.discovery_due

    @property
    def failing_servers(self) -> frozenset[str]:
        return self._runtime.failing_servers

    def restore_namespaces(
        self,
        *,
        saved_pins: Mapping[str, str],
        saved_mcps: Mapping[str, str],
        unreadable: bool,
    ) -> None:
        """Seed pinned namespaces from ``target/pins.json`` and saved target config.

        When ``pins.json`` was unreadable, only servers present in saved target
        config are verified; other servers are kept out of target config and
        refused at MCP App admission so a missing pin cannot silently rename a
        server past a deny hook.
        """
        self._assigned_namespaces.update({**saved_pins, **saved_mcps})
        self._verified_servers = set(saved_mcps) if unreadable else None
        if self._configured:
            self._register_names(self._runtime.snapshot)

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

    def _sources[T](self, cls: Callable[..., T]) -> dict[str, T]:
        namespaces = self._namespaces()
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
            for s in self._catalog.servers
            if (
                not s.disabled
                and not self._needs_sign_in(s.name)
                and (namespace := namespaces.get(s.name)) is not None
            )
        }

    def sources(self) -> dict[str, AgentMcpSource]:
        return self._sources(AgentMcpHostSource)

    def api_sources(self, *, retain: Iterable[str] = ()) -> dict[str, ApiMcpSource]:
        sources: dict[str, ApiMcpSource] = dict(self._sources(ApiMcpHostSource))
        for name in retain:
            if name in sources:
                continue
            namespace = self._assigned_namespaces.get(name)
            if namespace is None:
                continue
            sources[name] = ApiMcpHostSource(
                id=name, name=name, namespace=namespace, source_ref=name
            )
        return sources

    async def read(self) -> MCPRouteSnapshot:
        await self._discover()
        return self._align_snapshot(self._runtime.snapshot)

    async def reconfigure(
        self,
        configuration: ResolvedMCPCatalog,
        *,
        force_remote_discovery: bool,
        cached_only: bool = False,
    ) -> MCPRouteSnapshot:
        async with self._lock:
            self._catalog = configuration
            snapshot = await self._runtime.reconfigure(
                configuration,
                force_remote_discovery=force_remote_discovery,
                push_to_core=False,
                cached_only=cached_only,
            )
            self._configured = True
            self._register_names(snapshot)
            return self._align_snapshot(snapshot)

    async def discover_pending(self, *, refresh: bool = True) -> MCPRouteSnapshot:
        await self._discover()
        snapshot = await self._runtime.discover_pending(
            refresh=refresh, push_to_core=False
        )
        self._register_names(snapshot)
        return self._align_snapshot(snapshot)

    async def authorization_changed(
        self, *, name: str, descriptor_revision: str
    ) -> MCPRouteSnapshot:
        await self._discover()
        snapshot = await self._runtime.authorization_changed(
            name=name, descriptor_revision=descriptor_revision
        )
        self._register_names(snapshot)
        return self._align_snapshot(snapshot)

    async def suspend(self, *, name: str, tool_name: str | None) -> MCPRouteSnapshot:
        await self._discover()
        snapshot = await self._runtime.suspend(name=name, tool_name=tool_name)
        self._register_names(snapshot)
        return self._align_snapshot(snapshot)

    async def server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
        await self._discover()
        return _align_descriptors(
            await self._runtime.server_tools(server_name), self._namespaces()
        )

    async def read_resource(
        self, *, server_name: str, uri: str, admit: MCPReadAdmit
    ) -> JsonObject:
        await self._discover()
        return await self._runtime.read_resource(
            server_name=server_name, uri=uri, admit=admit
        )

    async def call_server_tool(
        self,
        *,
        server_name: str,
        remote_name: str,
        arguments: dict[str, Any],
        admit: MCPCallAdmit,
    ) -> MCPNormalizedResult:
        await self._discover()
        return await self._runtime.call_server_tool(
            server_name=server_name,
            remote_name=remote_name,
            arguments=arguments,
            admit=admit,
        )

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
        return replace(snapshot, groups=groups, sources=sources)

    async def list_tools(self, source: McpSourceConfiguration) -> McpToolCatalog:
        name = _server_name(source)
        if not self.is_namespace_verified(name):
            raise McpSourceUnavailableError(
                f"MCP server {name!r} is unavailable ({_UNVERIFIED_NAMESPACE_ERROR})"
            )
        await self._discover()
        state = self._state(name)
        if state is None:
            if name in self._core_servers and name in self._assigned_namespaces:
                # Retained placeholder for a server removed from config while
                # pin storage is degraded: offer no tools without triggering
                # unavailable notices or background probe retries.
                return McpToolCatalog()
            raise McpSourceUnavailableError(f"MCP server {name!r} is not configured")
        if state.status in {"disabled", "needs_auth"}:
            # As on a local Session, a disabled server or one waiting for sign-in
            # offers no tools and tells the model nothing; disabled servers can
            # stay in Core's saved config as namespace placeholders while pin
            # storage is degraded.
            return McpToolCatalog()
        if state.status not in {"connected", "enabled"}:
            raise McpSourceUnavailableError(
                f"MCP server {name!r} is unavailable ({state.error or state.status})"
            )
        group = next(
            (
                g
                for g in self._runtime.snapshot.groups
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

    async def call_tool(self, request: McpToolCallRequest) -> McpToolCallResult:
        name = _server_name(request.source)
        if not self.is_namespace_verified(name):
            raise McpSourceUnavailableError(
                f"MCP server {name!r} is unavailable ({_UNVERIFIED_NAMESPACE_ERROR})"
            )
        await self._discover()
        state = self._state(name)
        if state is None:
            raise McpSourceUnavailableError(f"MCP server {name!r} is not configured")
        if state.status == "disabled":
            raise McpSourceUnavailableError(
                f"MCP server {name!r} is unavailable (disabled)"
            )
        route = next(
            (
                r
                for r in self._runtime.snapshot.routes.values()
                if r.descriptor.server_name == name
                and r.tool_name == request.remote_tool_name
            ),
            None,
        )
        if route is None:
            raise McpSourceUnavailableError(
                f"MCP server {name!r} has no tool {request.remote_tool_name!r}"
            )
        try:
            result = await self._runtime.execute(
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
        await self._runtime.aclose()

    def _state(self, name: str) -> MCPSourceState | None:
        return next((s for s in self._runtime.snapshot.sources if s.name == name), None)

    def _needs_sign_in(self, name: str) -> bool:
        # Left out of the sources, as a disabled server is: a source listed
        # with no tools after a notice would read as recovered to the runtime.
        state = self._state(name)
        return state is not None and state.status == "needs_auth"

    async def _discover(self) -> None:
        async with self._lock:
            if not self._configured:
                snapshot = await self._runtime.reconfigure(
                    self._catalog,
                    force_remote_discovery=False,
                    push_to_core=False,
                    cached_only=True,
                )
                self._configured = True
                self._register_names(snapshot)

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
    if not isinstance(source, McpHostSourceConfiguration):
        raise ValueError(f"Vibe serves host MCP sources only, not {source.transport!r}")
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


__all__ = ["TargetSessionMCP", "to_mcp_tool_call_result"]
