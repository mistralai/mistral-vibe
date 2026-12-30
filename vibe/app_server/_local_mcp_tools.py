"""The user's local MCP tools, listed and called without a session.

Vibe Work in Desktop runs its agent on Mistral's servers, which cannot reach
an MCP server on the user's computer: Desktop asks the app server for the
tools (``mcp_local/tools/list``) and runs each call here
(``mcp_local/tools/call``). Code, Work and the CLI share one list of servers,
so this reads the one Code reads: the user's own config (admin-managed servers
included) and the user's local plugins, under the names a session gives them.
Never a project's: a repository could declare a server the user never chose.
A plugin server's name, and so its ``[tools.<name>_<tool>]`` permission, is
the one it gets outside any project: when a project's plugin declares the same
server, a Code session in that project names both apart and this one differs.

Stdio servers run on the process's shared stdio pool, so a server a Code
session also runs is the same process if the clients have the same MCP identity; HTTP servers are connected again for
each app server connection. Both share the descriptor cache.

There is no session, so no Session API procedure to go through (ADR 0020):
like Vibebot's local tools, this drives the local runtime's ``MCPRuntime``
directly, and stays on the local runtime until the target runtime has a
sessionless MCP procedure.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import Field, JsonValue, ValidationError

from vibe.app_server._dispatch import RequestFailure, method_not_found, validate_params
from vibe.app_server._local_mcp_servers import (
    SERVERS_LIST_METHOD,
    LocalMCPServerOrigin,
    LocalMCPServersListParams,
    LocalMCPServersListResponse,
    declaring_layer,
    project_local_mcp_servers,
    server_origin,
)
from vibe.app_server._mcp_results import (
    StructuredContentNotObjectError,
    mcp_app_tool_result,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server.protocol import McpAppToolResult, ProtocolErrorCode
from vibe.core.tools.base import BaseToolConfig
from vibe.core.tools.models import ToolPermission
from vibe.core.utils.matching import harness_mcp_server_prefix, namespace_excluded

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import (
        MCPClientInfo,
        MCPHTTPTransportPolicy,
        MCPRouteSnapshot,
        MCPToolFilter,
    )
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPRuntimeFailure,
        MCPToolRoute,
    )
    from mistralai_vibe_local_harness.vibe._mcp_runtime import MCPRuntime
    from vibe.app_server._http_pool import SharedHttpTransportPool
    from vibe.app_server._mcp_auth import MCPAuthenticationService
    from vibe.app_server._mcp_discovery_service import MCPDiscoveryService
    from vibe.app_server._mcp_stdio_pool_service import MCPStdioPoolService
    from vibe.app_server._plugin_mcp import PluginMCPCatalog
    from vibe.app_server._session_backend_port import ResolvedMCPCatalog
    from vibe.app_server.mcp_catalog import MCPCatalogService
    from vibe.core.config import MCPServer, VibeConfigSchema
    from vibe.core.config.orchestrator import ConfigOrchestrator
    from vibe.core.plugins import PluginMCPServerDefinition

logger = logging.getLogger(__name__)

LIST_METHOD: Final = "mcp_local/tools/list"
CALL_METHOD: Final = "mcp_local/tools/call"
LOCAL_MCP_METHODS: Final = frozenset({LIST_METHOD, CALL_METHOD, SERVERS_LIST_METHOD})

# The stable reason a call is refused, in the error's ``data.code``.
MCP_DISABLED: Final = "local_mcp_disabled"
UNKNOWN_SERVER: Final = "local_mcp_unknown_server"
SERVER_DISABLED: Final = "local_mcp_server_disabled"
SERVER_UNAVAILABLE: Final = "local_mcp_server_unavailable"
AUTHORIZATION_REQUIRED: Final = "local_mcp_authorization_required"
UNKNOWN_TOOL: Final = "local_mcp_unknown_tool"
TOOL_DENIED: Final = "local_mcp_tool_denied"
TOOL_FAILED: Final = "local_mcp_tool_failed"
UNAVAILABLE: Final = "local_mcp_unavailable"

# What the runtime raises once closed.
_RUNTIME_CLOSED: Final = "mcp_runtime_closed"
# What the harness reports for a server whose tools can be called.
_READY: Final = frozenset({"enabled", "connected"})

type LocalMCPApproval = Literal["ask", "always"]
type LocalMCPServerStatus = Literal["needs_auth", "unavailable"]


class LocalMCPToolsListParams(ProtocolModel):
    pass


class LocalMCPTool(ProtocolModel):
    """One tool of a ready server, as the model may call it."""

    server: str
    name: str
    description: str
    input_schema: dict[str, JsonValue]
    annotations: dict[str, JsonValue] | None = None
    # Vibe's per-tool permission, ``[tools.<server>_<tool>]``: the same choice
    # Code makes. A tool set to ``never`` is not listed.
    approval: LocalMCPApproval


class LocalMCPUnavailableServer(ProtocolModel):
    """A configured server whose tools cannot be listed now."""

    name: str
    status: LocalMCPServerStatus


class LocalMCPToolsListResponse(ProtocolModel):
    tools: list[LocalMCPTool] = Field(default_factory=list)
    unavailable_servers: list[LocalMCPUnavailableServer] = Field(default_factory=list)


class LocalMCPToolsCallParams(ProtocolModel):
    server: str = Field(min_length=1)
    tool: str = Field(min_length=1)
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class LocalMCPToolsCallResponse(ProtocolModel):
    # The server's ``CallToolResult``, unchanged.
    result: McpAppToolResult


@dataclass(frozen=True, slots=True)
class LocalMCPRuntimeSettings:
    """What the servers run with: a change opens them again under the new one."""

    cache_root: Path
    http: MCPHTTPTransportPolicy
    principal_scope: str


type ReadConfig = Callable[[], Awaitable[ConfigOrchestrator[VibeConfigSchema]]]
type PluginServers = Callable[
    [ConfigOrchestrator[VibeConfigSchema]],
    Awaitable[Sequence[PluginMCPServerDefinition]],
]
type NewPluginCatalog = Callable[[VibeConfigSchema], PluginMCPCatalog]


@dataclass(frozen=True, slots=True)
class LocalMCPDependencies:
    """What the tools take from the process.

    ``read_config`` is the user's own config, with no project's;
    ``plugin_servers`` the servers its local plugins declare, named by the
    catalog ``new_plugin_catalog`` builds, as a session's. The servers run on
    the process's shared stdio pool, discovery flights and HTTP transports.
    """

    read_config: ReadConfig
    plugin_servers: PluginServers
    new_plugin_catalog: NewPluginCatalog
    catalog: MCPCatalogService
    authentication: MCPAuthenticationService
    principal_scope: Callable[[], str]
    user_agent: Callable[[], str]
    client_info: Callable[[], MCPClientInfo | None]
    stdio_pool: MCPStdioPoolService
    discovery: MCPDiscoveryService
    http_pool: SharedHttpTransportPool


@dataclass(eq=False, slots=True)
class _Runtime:
    """One MCP runtime and what it runs with.

    Retired when the settings change or the servers are released, and closed
    once no request uses it any more, so a request never finds its runtime
    closed under it unless the connection closes. Closing runs in a task of
    its own: a request cancelled while it waits does not stop it halfway.
    """

    runtime: MCPRuntime
    authorization: Any
    settings: LocalMCPRuntimeSettings
    configure_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    configured: tuple[str, MCPToolFilter | None] | None = None
    refresh: asyncio.Task[None] | None = None
    users: int = 0
    retired: bool = False
    closing: asyncio.Task[None] | None = None

    def close(self) -> asyncio.Task[None]:
        """Starts closing, once; every caller waits for the same task."""
        if self.closing is None:
            self.closing = asyncio.create_task(
                self._close(), name="vibe-local-mcp-close"
            )
        return self.closing

    async def _close(self) -> None:
        refresh, self.refresh = self.refresh, None
        if refresh is not None:
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
        await self.runtime.aclose()


class LocalMCPTools:
    """The user's local MCP tools for one connection, read again on every call."""

    def __init__(self, dependencies: LocalMCPDependencies) -> None:
        self._dependencies = dependencies
        self._plugin_mcp: PluginMCPCatalog | None = None
        self._plugin_cache_root: Path | None = None
        self._catalog_lock = asyncio.Lock()
        self._runtime_lock = asyncio.Lock()
        self._current: _Runtime | None = None
        # Every runtime not closed yet, the retired ones still in use included.
        self._open_runtimes: set[_Runtime] = set()
        self._closed = False

    async def dispatch(self, method: str, raw_params: dict[str, Any]) -> ProtocolModel:
        match method:
            case "mcp_local/tools/list":
                validate_params(LocalMCPToolsListParams, raw_params)
                return await self.list_tools()
            case "mcp_local/tools/call":
                return await self.call_tool(
                    validate_params(LocalMCPToolsCallParams, raw_params)
                )
            case "mcp_local/servers/list":
                return await self.list_servers(
                    validate_params(LocalMCPServersListParams, raw_params)
                )
            case _:
                raise method_not_found(method)

    async def list_tools(self) -> LocalMCPToolsListResponse:
        orchestrator = await self._dependencies.read_config()
        config = orchestrator.config
        if not config.enable_mcp:
            await self.drop_runtime()
            return LocalMCPToolsListResponse()
        catalog = await self._catalog(orchestrator)
        if not catalog.servers:
            await self.drop_runtime()
            return LocalMCPToolsListResponse()
        async with self._using(config) as current:
            snapshot, _ = await self._configure(current, catalog, config, always=True)
        statuses = {source.name: source.status for source in snapshot.sources}
        tools: list[LocalMCPTool] = []
        for route in sorted(
            snapshot.routes.values(),
            key=lambda route: (
                route.descriptor.server_name,
                route.descriptor.remote_name,
            ),
        ):
            descriptor = route.descriptor
            if statuses.get(descriptor.server_name) not in _READY:
                continue
            approval = tool_approval(
                config, descriptor.server_name, descriptor.remote_name
            )
            if approval is None:
                continue
            tools.append(
                LocalMCPTool(
                    server=descriptor.server_name,
                    name=descriptor.remote_name,
                    description=descriptor.description,
                    input_schema=_json_object(descriptor.input_schema) or {},
                    annotations=_annotations(descriptor.annotations),
                    approval=approval,
                )
            )
        unavailable: list[LocalMCPUnavailableServer] = []
        for source in sorted(snapshot.sources, key=lambda source: source.name):
            match source.status:
                case "needs_auth" | "unavailable" as status:
                    unavailable.append(
                        LocalMCPUnavailableServer(name=source.name, status=status)
                    )
                case _:
                    pass
        return LocalMCPToolsListResponse(tools=tools, unavailable_servers=unavailable)

    async def call_tool(
        self, params: LocalMCPToolsCallParams
    ) -> LocalMCPToolsCallResponse:
        from mistralai_vibe_local_harness.vibe._mcp_models import MCPRuntimeFailure

        orchestrator = await self._dependencies.read_config()
        config = orchestrator.config
        if not config.enable_mcp:
            await self.drop_runtime()
            raise _refusal(
                ProtocolErrorCode.FORBIDDEN,
                MCP_DISABLED,
                "MCP servers are turned off in Vibe's config (enable_mcp)",
            )
        catalog = await self._catalog(orchestrator)
        server = next((s for s in catalog.servers if s.name == params.server), None)
        if server is None:
            raise _refusal(
                ProtocolErrorCode.NOT_FOUND,
                UNKNOWN_SERVER,
                f"No local MCP server named {params.server!r}",
            )
        if server.disabled or namespace_excluded(
            harness_mcp_server_prefix(server.name),
            config.enabled_tools,
            config.disabled_tools,
        ):
            raise _server_disabled(params.server)
        if tool_approval(config, params.server, params.tool) is None:
            raise _refusal(
                ProtocolErrorCode.FORBIDDEN,
                TOOL_DENIED,
                f"The tool {params.tool!r} of {params.server!r} is denied by "
                "Vibe's tool permissions",
            )
        async with self._using(config) as current:
            snapshot, fresh = await self._configure(
                current, catalog, config, always=False
            )
            route = _route(snapshot, params.server, params.tool)
            if route is None and not fresh and not _ready(snapshot, params.server):
                # The server may have come up or signed in since the servers
                # were last configured.
                snapshot, _ = await self._configure(
                    current, catalog, config, always=True
                )
                route = _route(snapshot, params.server, params.tool)
            if route is None:
                raise _missing_route(snapshot, params.server, params.tool)
            try:
                result = await current.runtime.execute(
                    group_name=route.group_name,
                    tool_name=route.tool_name,
                    arguments=params.arguments,
                )
            except MCPRuntimeFailure as exc:
                raise _call_failure(
                    params, exc, stdio=server.transport == "stdio"
                ) from exc
        try:
            return LocalMCPToolsCallResponse(result=mcp_app_tool_result(result))
        except StructuredContentNotObjectError as exc:
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR, str(exc), {"code": TOOL_FAILED}
            ) from exc

    async def list_servers(
        self, params: LocalMCPServersListParams
    ) -> LocalMCPServersListResponse:
        """Every server ``list_tools`` serves, for a settings screen: the
        user's configured ones in config order, then their plugins'.

        Without ``wait``, each is in the state this connection's servers were
        last seen in, and nothing starts: one this connection has not run yet
        is ``starting``. With it, as ``list_tools`` sees them.
        """
        from vibe.app_server._config_introspect import locking_layers

        orchestrator = await self._dependencies.read_config()
        config = orchestrator.config
        if not config.enable_mcp:
            # As ``list_tools``: the servers it ran stop.
            await self.drop_runtime()
            return LocalMCPServersListResponse(enabled=False)
        catalog = await self._catalog(orchestrator)
        snapshot: MCPRouteSnapshot | None = None
        if not catalog.servers:
            await self.drop_runtime()
        elif params.wait:
            async with self._using(config) as current:
                snapshot, _ = await self._configure(
                    current, catalog, config, always=True
                )
        elif self._current is not None:
            snapshot = self._current.runtime.snapshot
        writable = orchestrator.writable_layer_name
        locking = locking_layers(orchestrator)
        servers: list[tuple[MCPServer, LocalMCPServerOrigin, str | None]] = [
            (
                server,
                server_origin(
                    declaring_layer(orchestrator.layers, server.name),
                    writable=writable,
                    locking=locking,
                ),
                None,
            )
            for server in config.mcp_servers
        ]
        configured = {server.name for server in config.mcp_servers}
        servers.extend(
            (source.entry.server, "plugin", source.plugin_name)
            for source in (
                () if self._plugin_mcp is None else self._plugin_mcp.sources()
            )
            if source.name not in configured
        )
        return LocalMCPServersListResponse(
            enabled=True,
            servers=project_local_mcp_servers(
                servers,
                snapshot,
                waited=params.wait,
                enabled_tools=config.enabled_tools,
                disabled_tools=config.disabled_tools,
            ),
        )

    async def aclose(self) -> None:
        """Closes every runtime now, released ones a request still uses
        included, and refuses the requests that come after.
        """
        async with self._runtime_lock:
            self._closed = True
            self._current = None
            runtimes = list(self._open_runtimes)
            for runtime in runtimes:
                runtime.retired = True
        await asyncio.gather(*(self._close(runtime) for runtime in runtimes))

    async def drop_runtime(self) -> None:
        """Releases the servers once no request uses them; the next request
        opens them again.
        """
        async with self._runtime_lock:
            current, self._current = self._current, None
            idle = current is not None and _retire(current)
        if idle and current is not None:
            await self._close(current)

    async def _close(self, runtime: _Runtime) -> None:
        """Closes ``runtime``; it stays open to ``aclose`` until it is closed."""
        closing = runtime.close()
        closing.add_done_callback(lambda _: self._open_runtimes.discard(runtime))
        await asyncio.shield(closing)

    async def _catalog(
        self, orchestrator: ConfigOrchestrator[VibeConfigSchema]
    ) -> ResolvedMCPCatalog:
        """The user's configured servers, then their local plugins' servers
        under the names a session gives them; a configured server keeps its
        name.
        """
        from vibe.app_server._mcp_paths import plugin_mcp_descriptor_cache_root
        from vibe.app_server._runtime import merge_plugin_mcp_into_catalog

        dependencies = self._dependencies
        scope = dependencies.principal_scope()
        definitions = await dependencies.plugin_servers(orchestrator)
        async with self._catalog_lock:
            configured = await dependencies.catalog.resolve_catalog(
                orchestrator, owner=self, principal_scope=scope
            )
            # Built again when its descriptor cache moves, as the runtime is.
            cache_root = plugin_mcp_descriptor_cache_root(orchestrator.config)
            if self._plugin_mcp is None or self._plugin_cache_root != cache_root:
                self._plugin_mcp = dependencies.new_plugin_catalog(orchestrator.config)
                self._plugin_cache_root = cache_root
            await self._plugin_mcp.bind(definitions)
            return merge_plugin_mcp_into_catalog(
                configured,
                self._plugin_mcp,
                authentication=dependencies.authentication,
                principal_scope=scope,
            )

    @asynccontextmanager
    async def _using(self, config: VibeConfigSchema) -> AsyncIterator[_Runtime]:
        """The runtime for ``config``'s settings, kept open while in use."""
        from mistralai_vibe_local_harness.vibe._mcp_models import MCPRuntimeFailure

        settings = self._settings(config)
        async with self._runtime_lock:
            if self._closed:
                raise _shutting_down()
            current = self._current
            stale = None
            if current is None or current.settings != settings:
                stale, current = current, self._open(settings)
                self._current = current
            self._open_runtimes.add(current)
            current.users += 1
            idle = stale is not None and _retire(stale)
        try:
            if idle and stale is not None:
                await self._close(stale)
            yield current
        except MCPRuntimeFailure as exc:
            # Only the connection closing closes a runtime in use.
            if exc.code == _RUNTIME_CLOSED:
                raise _shutting_down() from exc
            raise
        finally:
            # No await before the count is down: a cancelled request still
            # gives its runtime back.
            current.users -= 1
            if current.retired and current.users == 0:
                await self._close(current)

    def _settings(self, config: VibeConfigSchema) -> LocalMCPRuntimeSettings:
        """What a session of ``config`` would run its servers with."""
        from mistralai_vibe_local_harness.vibe import MCPHTTPTransportPolicy
        from vibe.app_server._mcp_paths import mcp_descriptor_cache_root
        from vibe.utils.http import harness_client_certificate

        dependencies = self._dependencies
        return LocalMCPRuntimeSettings(
            cache_root=mcp_descriptor_cache_root(config),
            http=MCPHTTPTransportPolicy(
                enable_system_trust_store=config.enable_system_trust_store,
                client_certificate=harness_client_certificate(
                    config.tls_client_certificate()
                ),
                user_agent=dependencies.user_agent(),
                client_info=dependencies.client_info(),
                http_transport_pool=dependencies.http_pool.local,
            ),
            principal_scope=dependencies.principal_scope(),
        )

    def _open(self, settings: LocalMCPRuntimeSettings) -> _Runtime:
        """A runtime as a session's: the process's stdio pool, discovery
        flights and descriptor cache, with the same refresh policy.
        """
        from mistralai_vibe_local_harness.vibe import MCPDescriptorCachePolicy
        from mistralai_vibe_local_harness.vibe._mcp_runtime import MCPRuntime
        from vibe.app_server._unified_harness_backend_adapter import (
            _MCP_DESCRIPTOR_REFRESH_AFTER_S,  # pyright: ignore[reportPrivateUsage]
            _HarnessMCPAuthorizationProviderAdapter,  # pyright: ignore[reportPrivateUsage]
        )

        dependencies = self._dependencies
        authorization = _HarnessMCPAuthorizationProviderAdapter(
            dependencies.authentication, principal_scope=settings.principal_scope
        )
        runtime = MCPRuntime(
            cache_root=settings.cache_root,
            cache_policy=MCPDescriptorCachePolicy(
                refresh_after_s=_MCP_DESCRIPTOR_REFRESH_AFTER_S
            ),
            authorization_provider=authorization,
            http_transport_policy=settings.http,
            stdio_pool=dependencies.stdio_pool.pool(),
            stdio_client_info=settings.http.client_info,
            principal_scope=settings.principal_scope,
            discovery_flights=dependencies.discovery.flights(),
        )
        return _Runtime(runtime=runtime, authorization=authorization, settings=settings)

    async def _configure(
        self,
        current: _Runtime,
        catalog: ResolvedMCPCatalog,
        config: VibeConfigSchema,
        *,
        always: bool,
    ) -> tuple[MCPRouteSnapshot, bool]:
        """Runs ``catalog`` on ``current``, and whether it did. A listing
        always does, to report each server as it is now; a call only when the
        servers changed.

        As a session opens: from cached descriptors, then waiting only for
        the servers with no tools yet, while those due a refresh are
        refreshed in the background.
        """
        from vibe.app_server._unified_harness_backend_adapter import (
            _harness_mcp_catalog,  # pyright: ignore[reportPrivateUsage]
            _mcp_tool_filter,  # pyright: ignore[reportPrivateUsage]
        )

        tool_filter = _mcp_tool_filter(config)
        key = (catalog.revision, tool_filter)
        runtime = current.runtime
        async with current.configure_lock:
            if not always and current.configured == key:
                return runtime.snapshot, False
            current.authorization.update_plugin_server_names(catalog)
            await runtime.reconfigure(
                _harness_mcp_catalog(catalog, tool_filter),
                force_remote_discovery=False,
                push_to_core=False,
                cached_only=True,
            )
            current.configured = key
        # Outside the lock: a call to a server that is ready need not wait
        # for another one to start. The runtime joins concurrent discoveries.
        snapshot = await runtime.discover_pending(push_to_core=False, refresh=False)
        self._refresh_in_background(current)
        return snapshot, True

    def _refresh_in_background(self, current: _Runtime) -> None:
        if not current.runtime.discovery_due:
            return
        if current.refresh is not None and not current.refresh.done():
            return
        current.refresh = asyncio.create_task(
            _refresh(current.runtime), name="vibe-local-mcp-refresh"
        )


async def _refresh(runtime: MCPRuntime) -> None:
    try:
        await runtime.discover_pending(push_to_core=False, refresh=True)
    except Exception:
        logger.warning("Refreshing the local MCP tools failed", exc_info=True)


def _retire(current: _Runtime) -> bool:
    """Retires ``current``; whether it is idle, so closing is the caller's."""
    current.retired = True
    return current.users == 0


def _ready(snapshot: MCPRouteSnapshot, server: str) -> bool:
    return any(
        source.name == server and source.status in _READY for source in snapshot.sources
    )


def tool_approval(
    config: VibeConfigSchema, server: str, tool: str
) -> LocalMCPApproval | None:
    """Vibe's permission for a server's tool, as Code reads it: ``ask``
    unless ``[tools.<server>_<tool>]`` says ``always``; None for ``never``.
    """
    from mistralai_vibe_local_harness.vibe._mcp_naming import mcp_tool_config_name

    overrides = config.tools.get(mcp_tool_config_name(server, tool))
    if overrides is None:
        return "ask"
    try:
        permission = BaseToolConfig.model_validate({
            "permission": ToolPermission.ASK,
            **overrides,
        }).permission
    except ValidationError:
        return "ask"
    match permission:
        case ToolPermission.ALWAYS:
            return "always"
        case ToolPermission.NEVER:
            return None
        case _:
            return "ask"


def _route(snapshot: MCPRouteSnapshot, server: str, tool: str) -> MCPToolRoute | None:
    return next(
        (
            route
            for route in snapshot.routes.values()
            if route.descriptor.server_name == server
            and route.descriptor.remote_name == tool
        ),
        None,
    )


def _missing_route(
    snapshot: MCPRouteSnapshot, server: str, tool: str
) -> RequestFailure:
    status = next(
        (source.status for source in snapshot.sources if source.name == server), None
    )
    if status == "needs_auth":
        return _refusal(
            ProtocolErrorCode.UNAUTHORIZED,
            AUTHORIZATION_REQUIRED,
            f"The MCP server {server!r} needs the user to sign in",
        )
    if status == "disabled":
        return _server_disabled(server)
    if status not in _READY:
        return _refusal(
            ProtocolErrorCode.CONFLICT,
            SERVER_UNAVAILABLE,
            f"The MCP server {server!r} is not available on this computer",
        )
    listed = next(
        (
            descriptor
            for descriptor in snapshot.tools
            if descriptor.server_name == server and descriptor.remote_name == tool
        ),
        None,
    )
    if listed is not None and listed.user_disabled:
        return _refusal(
            ProtocolErrorCode.FORBIDDEN,
            TOOL_DENIED,
            f"The tool {tool!r} of {server!r} is turned off",
        )
    return _refusal(
        ProtocolErrorCode.NOT_FOUND,
        UNKNOWN_TOOL,
        f"The MCP server {server!r} has no tool {tool!r} the model may call",
    )


def _server_disabled(server: str) -> RequestFailure:
    return _refusal(
        ProtocolErrorCode.FORBIDDEN,
        SERVER_DISABLED,
        f"The MCP server {server!r} is turned off",
    )


def _shutting_down() -> RequestFailure:
    return _refusal(
        ProtocolErrorCode.CONFLICT,
        UNAVAILABLE,
        "Local MCP tools are shutting down on this computer",
    )


def _call_failure(
    params: LocalMCPToolsCallParams, exc: MCPRuntimeFailure, *, stdio: bool
) -> RequestFailure:
    """The failure code is safe to report; a chained exception may include
    the command, URL or payload.
    """
    if exc.code == _RUNTIME_CLOSED:
        return _shutting_down()
    logger.warning(
        "A local MCP tool call failed (%s)",
        exc.code,
        extra={"server": params.server, "tool": params.tool, "code": exc.code},
        exc_info=None if stdio else exc,
    )
    if exc.code == "mcp_authorization_required":
        return _refusal(
            ProtocolErrorCode.UNAUTHORIZED,
            AUTHORIZATION_REQUIRED,
            f"The MCP server {params.server!r} needs the user to sign in",
        )
    if stdio and exc.before_call_step is not None:
        # Only a call known not to have reached the process can be refused:
        # a refusal tells the caller that the tool did not run.
        return RequestFailure(
            ProtocolErrorCode.CONFLICT,
            f"The MCP server {params.server!r} could not take the call ({exc.code})",
            {"code": SERVER_UNAVAILABLE, "mcpCode": exc.code},
        )
    return RequestFailure(
        ProtocolErrorCode.INTERNAL_ERROR,
        f"The tool {params.tool!r} of {params.server!r} failed on this "
        f"computer ({exc.code})",
        {"code": TOOL_FAILED, "mcpCode": exc.code},
    )


def _json_object(value: object) -> dict[str, JsonValue] | None:
    if not isinstance(value, Mapping):
        return None
    return {str(key): item for key, item in value.items()}


def _annotations(value: object) -> dict[str, JsonValue] | None:
    """The tool's MCP annotations as the server sent them: the client's model
    spells each hint it left out as null.
    """
    annotations = _json_object(value)
    if annotations is None:
        return None
    return {key: hint for key, hint in annotations.items() if hint is not None}


def _refusal(code: ProtocolErrorCode, reason: str, message: str) -> RequestFailure:
    return RequestFailure(code, message, {"code": reason})


__all__ = [
    "AUTHORIZATION_REQUIRED",
    "CALL_METHOD",
    "LIST_METHOD",
    "LOCAL_MCP_METHODS",
    "MCP_DISABLED",
    "SERVER_DISABLED",
    "SERVER_UNAVAILABLE",
    "TOOL_DENIED",
    "TOOL_FAILED",
    "UNAVAILABLE",
    "UNKNOWN_SERVER",
    "UNKNOWN_TOOL",
    "LocalMCPDependencies",
    "LocalMCPRuntimeSettings",
    "LocalMCPTool",
    "LocalMCPTools",
    "LocalMCPToolsCallParams",
    "LocalMCPToolsCallResponse",
    "LocalMCPToolsListParams",
    "LocalMCPToolsListResponse",
    "LocalMCPUnavailableServer",
    "tool_approval",
]
