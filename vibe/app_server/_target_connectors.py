from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Set as AbstractSet
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any

from mistralai.vibe.harness.app_server.session import (
    ConnectorAllowlistSelection as AgentConnectorAllowlistSelection,
    MistralConnectorConfiguration as AgentMistralConnectorConfiguration,
)
from mistralai.vibe.harness.runtime.capabilities import (
    MistralConnectorConfiguration,
    MistralConnectorDescriptor,
)
from mistralai.vibe.harness.runtime.capabilities.models import (
    McpHostSourceConfiguration,
    McpRemoteToolDefinition,
    McpToolCatalog,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpSourceUnavailableError,
    McpToolCallRequest,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mistral_connectors import (
    MistralConnectorHost,
    MistralConnectorHostListing,
)

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ConnectorAllowlistSelection as ApiConnectorAllowlistSelection,
    MistralConnectorConfiguration as ApiMistralConnectorConfiguration,
)
from mistralai_vibe_local_harness.vibe import (
    ConnectorGatewayClient,
    ConnectorRouteSnapshot,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
)
from mistralai_vibe_local_harness.vibe._connector_runtime import (
    ConnectorAuthorizationRequiredSignal,
    ConnectorRuntime,
    ConnectorRuntimeFailure,
)
from vibe.app_server._target_mcp import to_mcp_tool_call_result
from vibe.app_server.connector_catalog import connector_tool_config_name

if TYPE_CHECKING:
    from mistralai.vibe.harness.runtime.capabilities.models import (
        McpSourceConfiguration,
        McpToolCallResult,
    )

    from mistralai_vibe_local_harness.vibe._connector_models import (
        ConnectorSourceState,
        ConnectorToolDescriptor,
    )
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext

CONNECTOR_SOURCE_REF_PREFIX = "connector:"


class TargetSessionConnectors(MistralConnectorHost):
    def __init__(self, context: UnifiedSessionContext, session_id: str) -> None:
        from vibe.app_server._unified_harness_backend_adapter import (
            _connector_headers_resolver,  # pyright: ignore[reportPrivateUsage]
            _harness_connector_catalog,  # pyright: ignore[reportPrivateUsage]
            _harness_connector_selection,  # pyright: ignore[reportPrivateUsage]
        )

        gateway = ConnectorGatewayClient(
            base_url=context.connector_base_url,
            api_key="",
            enable_system_trust_store=context.mcp_enable_system_trust_store,
            client_certificate=context.mcp_client_certificate,
            headers_resolver=_connector_headers_resolver(context),
            user_agent=context.mcp_user_agent,
            http_transport_pool=context.http_transport_pool,
        )
        self.on_auth_required: (
            Callable[[ConnectorAuthorizationRequiredSignal], None] | None
        ) = None
        self._runtime = ConnectorRuntime(
            gateway, event_sink=self._on_runtime_event, session_id=session_id
        )
        self._catalog = (
            _harness_connector_catalog(context.connector_catalog)
            if context.connector_catalog is not None
            else ResolvedConnectorCatalog(revision="", connectors=())
        )
        self._selection = (
            _harness_connector_selection(context.connector_selection)
            if context.connector_selection is not None
            else ResolvedConnectorSelection(
                selection_revision="",
                enable_connectors=False,
                implicit_source_enabled=False,
                connector_settings=(),
                enabled_tools=(),
                disabled_tools=(),
            )
        )
        self._provided_names = context.provided_names
        self._lock = asyncio.Lock()
        self._configured = False

    def _on_runtime_event(self, event: object) -> None:
        if (
            isinstance(event, ConnectorAuthorizationRequiredSignal)
            and self.on_auth_required is not None
        ):
            self.on_auth_required(event)

    @staticmethod
    def is_connector_source(source: McpSourceConfiguration) -> bool:
        return isinstance(
            source, McpHostSourceConfiguration
        ) and source.source_ref.startswith(CONNECTOR_SOURCE_REF_PREFIX)

    def _config[T](
        self, cfg_cls: Callable[..., T], sel_cls: Callable[..., Any]
    ) -> T | None:
        aliases = sorted(
            s.alias
            for s in self._runtime.snapshot.sources
            if s.status != "disabled"
            and (s.status != "connected" or any(t.enabled for t in s.tools))
        )
        if not aliases:
            return None
        return cfg_cls(
            selection=sel_cls(connector_ids=aliases), authentication="existing_only"
        )

    def agent_configuration(self) -> AgentMistralConnectorConfiguration | None:
        return self._config(
            AgentMistralConnectorConfiguration, AgentConnectorAllowlistSelection
        )

    def api_configuration(self) -> ApiMistralConnectorConfiguration | None:
        return self._config(
            ApiMistralConnectorConfiguration, ApiConnectorAllowlistSelection
        )

    async def read(self) -> ConnectorRouteSnapshot:
        await self._ensure_configured()
        return self._runtime.snapshot

    async def reconfigure(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        *,
        push_to_core: bool = True,
    ) -> ConnectorRouteSnapshot:
        async with self._lock:
            self._catalog = catalog
            self._selection = selection
            snapshot = await self._runtime.reconfigure(
                catalog, selection, push_to_core=push_to_core
            )
            self._configured = True
            self._register_names(snapshot)
            return snapshot

    async def suspend(
        self, *, alias: str, tool_name: str | None
    ) -> ConnectorRouteSnapshot:
        await self._ensure_configured()
        snapshot = await self._runtime.suspend(alias=alias, tool_name=tool_name)
        self._register_names(snapshot)
        return snapshot

    def hold_calls(self, *, timeout_s: float) -> AbstractAsyncContextManager[None]:
        return self._runtime.hold_calls(timeout_s=timeout_s)

    async def list_connectors(
        self,
        configuration: MistralConnectorConfiguration,
        *,
        without_tool_catalogs: AbstractSet[str] = frozenset(),
    ) -> MistralConnectorHostListing:
        del configuration
        await self._ensure_configured()
        return [
            d
            for s in self._runtime.snapshot.sources
            if (
                d := _descriptor(
                    s, include_catalog=s.alias not in without_tool_catalogs
                )
            )
            is not None
        ]

    async def apply_connected_connectors(
        self, connector_ids: list[str]
    ) -> Mapping[str, Mapping[str, str]] | None:
        del connector_ids
        return None

    async def list_tools(self, source: McpSourceConfiguration) -> McpToolCatalog:
        alias = _connector_alias(source)
        await self._ensure_configured()
        state = self._source(alias)
        if state is None or state.status != "connected":
            raise McpSourceUnavailableError(f"Connector {alias!r} is not available")
        enabled = [t for t in state.tools if t.enabled]
        if not enabled:
            return McpToolCatalog()
        return McpToolCatalog(
            tools=[_listed(t) for t in enabled],
            instructions=f"Tools provided by connector {state.display_name}.",
        )

    async def call_tool(self, request: McpToolCallRequest) -> McpToolCallResult:
        alias = _connector_alias(request.source)
        await self._ensure_configured()
        state = self._source(alias)
        if state is None:
            raise McpSourceUnavailableError(f"Connector {alias!r} is not configured")
        tool = next(
            (
                t
                for t in state.tools
                if t.enabled and t.programmatic_name == request.remote_tool_name
            ),
            None,
        )
        if tool is None:
            raise McpSourceUnavailableError(
                f"Connector {alias!r} has no tool {request.remote_tool_name!r}"
            )
        try:
            result = await self._runtime.execute(
                group_name=tool.group_name,
                tool_name=tool.programmatic_name,
                arguments=dict(request.arguments),
            )
        except ConnectorRuntimeFailure as exc:
            if exc.code == "connector_authorization_required":
                await self._runtime.publish_pending_authorization(
                    group_name=tool.group_name, tool_name=tool.programmatic_name
                )
            raise McpSourceUnavailableError(str(exc)) from exc
        return to_mcp_tool_call_result(result)

    async def aclose(self) -> None:
        await self._runtime.aclose()

    def _source(self, alias: str) -> ConnectorSourceState | None:
        return next(
            (s for s in self._runtime.snapshot.sources if s.alias == alias), None
        )

    async def _ensure_configured(self) -> None:
        async with self._lock:
            if not self._configured:
                snapshot = await self._runtime.reconfigure(
                    self._catalog, self._selection, push_to_core=False
                )
                self._configured = True
                self._register_names(snapshot)

    def _register_names(self, snapshot: ConnectorRouteSnapshot) -> None:
        self._provided_names.register(
            "connector",
            {
                f"{t.group_name}.{t.programmatic_name}": connector_tool_config_name(
                    t.alias, t.remote_name
                )
                for g in snapshot.groups
                for t in g.tools
            },
        )


def _connector_alias(source: McpSourceConfiguration) -> str:
    if not isinstance(source, McpHostSourceConfiguration):
        raise ValueError(
            f"Vibe serves host connector sources only, not {source.transport!r}"
        )
    if not source.source_ref.startswith(CONNECTOR_SOURCE_REF_PREFIX):
        raise ValueError(f"Not a connector source ref: {source.source_ref!r}")
    return source.source_ref.removeprefix(CONNECTOR_SOURCE_REF_PREFIX)


def _descriptor(
    source: ConnectorSourceState, *, include_catalog: bool
) -> MistralConnectorDescriptor | None:
    if source.status == "disabled":
        return None
    if source.status == "needs_auth":
        return MistralConnectorDescriptor(
            id=source.alias, name=source.display_name, status="unauthenticated"
        )
    if source.status != "connected":
        return MistralConnectorDescriptor(
            id=source.alias,
            name=source.display_name,
            status="unavailable",
            unavailable_reason=source.error
            or f"Connector {source.display_name} is unavailable",
        )
    enabled = [t for t in source.tools if t.enabled]
    if not enabled:
        return None
    ref = f"{CONNECTOR_SOURCE_REF_PREFIX}{source.alias}"
    return MistralConnectorDescriptor(
        id=source.alias,
        name=source.display_name,
        status="authenticated",
        mcp_source=McpHostSourceConfiguration(
            id=ref,
            name=source.display_name,
            namespace=enabled[0].group_name,
            source_ref=ref,
        ),
        tool_catalog=(
            McpToolCatalog(
                tools=[_listed(t) for t in enabled],
                instructions=f"Tools provided by connector {source.display_name}.",
            )
            if include_catalog
            else None
        ),
    )


def _listed(tool: ConnectorToolDescriptor) -> McpRemoteToolDefinition:
    return McpRemoteToolDefinition.model_validate({
        "name": tool.programmatic_name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
    })


__all__ = ["CONNECTOR_SOURCE_REF_PREFIX", "TargetSessionConnectors"]
