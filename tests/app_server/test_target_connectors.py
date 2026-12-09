from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from mistralai.vibe.harness.runtime.capabilities import MistralConnectorConfiguration
from mistralai.vibe.harness.runtime.capabilities.models import (
    McpHostSourceConfiguration,
    McpHttpSourceConfiguration,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpSourceUnavailableError,
    McpToolCallRequest,
)
import pytest

from mistralai_vibe_local_harness.vibe._connector_models import (
    ConnectorRouteSnapshot,
    ConnectorSourceState,
    ConnectorToolDescriptor,
    ConnectorToolGroup,
    ResolvedConnector,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
    ResolvedConnectorTool,
)
from mistralai_vibe_local_harness.vibe._connector_runtime import (
    ConnectorAuthorizationRequiredSignal,
    ConnectorRuntime,
    ConnectorRuntimeFailure,
)
from vibe.app_server._target_connectors import (
    CONNECTOR_SOURCE_REF_PREFIX,
    TargetSessionConnectors,
)
from vibe.app_server._target_session_store import _SessionConnectorHost
from vibe.app_server._unified_permissions import ProvidedToolNames

pytestmark = pytest.mark.asyncio


def _target_connectors(
    *sources: ConnectorSourceState,
    groups: tuple[ConnectorToolGroup, ...] = (),
    provided_names: ProvidedToolNames | None = None,
) -> TargetSessionConnectors:
    snapshot = ConnectorRouteSnapshot(
        catalog_revision="rev",
        selection_revision="sel",
        route_revision="route",
        groups=groups,
        routes={},
        sources=sources,
    )
    connectors = object.__new__(TargetSessionConnectors)
    connectors._catalog = cast(Any, None)
    connectors._selection = cast(Any, None)
    connectors._runtime = cast(
        Any,
        SimpleNamespace(
            snapshot=snapshot, reconfigure=AsyncMock(return_value=snapshot)
        ),
    )
    connectors._provided_names = provided_names or ProvidedToolNames()
    connectors._lock = asyncio.Lock()
    connectors._configured = True
    return connectors


def _call_request(alias: str, tool: str = "search") -> McpToolCallRequest:
    ref = f"{CONNECTOR_SOURCE_REF_PREFIX}{alias}"
    return McpToolCallRequest(
        action_id="a1",
        turn_id="t1",
        call_id="c1",
        source=McpHostSourceConfiguration(
            id=ref, name=alias, namespace=f"connector_{alias}", source_ref=ref
        ),
        remote_tool_name=tool,
        arguments={},
    )


async def test_connector_errors_and_closed_session() -> None:
    connectors = _target_connectors(
        ConnectorSourceState(
            raw_id="raw-linear",
            alias="linear",
            display_name="Linear",
            status="connected",
            tools=(),
        )
    )
    with pytest.raises(McpSourceUnavailableError, match="has no tool"):
        await connectors.call_tool(_call_request("linear", "missing"))
    with pytest.raises(McpSourceUnavailableError, match="not configured"):
        await connectors.call_tool(_call_request("unknown"))
    with pytest.raises(ValueError, match="host connector sources only"):
        await connectors.list_tools(
            McpHttpSourceConfiguration(
                id="linear",
                name="linear",
                namespace="connector_linear",
                url="https://example.test",
            )
        )
    assert (
        await _SessionConnectorHost({}, "closed").list_connectors(
            MistralConnectorConfiguration()
        )
        == []
    )


async def test_register_names_uses_connector_key_and_published_name() -> None:
    tool = ConnectorToolDescriptor(
        raw_connector_id="raw-linear",
        alias="linear",
        remote_name="search-issues",
        group_name="connector_linear",
        programmatic_name="search_issues",
        display_name="Search Issues",
        description="Search issues",
        input_schema={"type": "object", "properties": {}},
        enabled=True,
    )
    names = ProvidedToolNames()
    connectors = _target_connectors(
        ConnectorSourceState(
            raw_id="raw-linear",
            alias="linear",
            display_name="Linear",
            status="connected",
            tools=(tool,),
        ),
        groups=(
            ConnectorToolGroup(
                name="connector_linear", description="Linear", tools=(tool,)
            ),
        ),
        provided_names=names,
    )
    await connectors.reconfigure(cast(Any, None), cast(Any, None))
    assert (
        names.resolve("connector_linear.search_issues")
        == "connector_linear_search-issues"
    )
    names.register("connector", {})
    assert (
        names.resolve("connector_linear.search_issues")
        == "connector_linear.search_issues"
    )


async def test_connector_authorization_required_publishes_signal() -> None:
    gateway = SimpleNamespace(
        call=AsyncMock(
            side_effect=ConnectorRuntimeFailure(
                "connector_authorization_required", "token expired"
            )
        ),
        aclose=AsyncMock(),
    )
    connectors = object.__new__(TargetSessionConnectors)
    connectors.on_auth_required = None
    connectors._runtime = ConnectorRuntime(
        cast(Any, gateway),
        event_sink=connectors._on_runtime_event,
        session_id="session-1",
    )
    connectors._catalog = ResolvedConnectorCatalog(
        revision="rev-1",
        connectors=(
            ResolvedConnector(
                raw_id="raw-linear",
                alias="linear",
                display_name="Linear",
                ready=True,
                auth_action="oauth",
                tools=(
                    ResolvedConnectorTool(
                        raw_name="search",
                        description="Search",
                        input_schema={"type": "object", "properties": {}},
                    ),
                ),
            ),
        ),
    )
    connectors._selection = ResolvedConnectorSelection(
        selection_revision="sel-1",
        enable_connectors=True,
        implicit_source_enabled=True,
        connector_settings=(),
        enabled_tools=(),
        disabled_tools=(),
    )
    connectors._provided_names = ProvidedToolNames()
    connectors._lock = asyncio.Lock()
    connectors._configured = False

    signals: list[ConnectorAuthorizationRequiredSignal] = []
    connectors.on_auth_required = signals.append

    with pytest.raises(McpSourceUnavailableError, match="token expired"):
        await connectors.call_tool(_call_request("linear"))

    assert [(s.alias, s.raw_connector_id, s.reason) for s in signals] == [
        ("linear", "raw-linear", "gateway_rejected")
    ]
    await connectors.aclose()


async def test_configuration_includes_unauthenticated_connectors() -> None:
    connectors = _target_connectors(
        ConnectorSourceState(
            raw_id="raw-linear",
            alias="linear",
            display_name="Linear",
            status="needs_auth",
            tools=(),
        ),
        ConnectorSourceState(
            raw_id="raw-disabled",
            alias="disabled",
            display_name="Disabled",
            status="disabled",
            tools=(),
        ),
        ConnectorSourceState(
            raw_id="raw-empty",
            alias="empty",
            display_name="Empty",
            status="connected",
            tools=(),
        ),
    )
    agent_cfg = connectors.agent_configuration()
    api_cfg = connectors.api_configuration()
    assert agent_cfg is not None
    assert api_cfg is not None
    assert agent_cfg.selection.model_dump(by_alias=False)["connector_ids"] == ["linear"]
    assert api_cfg.selection.model_dump(by_alias=False)["connector_ids"] == ["linear"]


async def test_reconfigure_push_to_core_recovers_connector_from_needs_auth() -> None:
    gateway = SimpleNamespace(
        call=AsyncMock(
            side_effect=ConnectorRuntimeFailure(
                "connector_authorization_required", "token expired"
            )
        ),
        aclose=AsyncMock(),
    )
    connectors = object.__new__(TargetSessionConnectors)
    connectors.on_auth_required = None
    connectors._runtime = ConnectorRuntime(
        cast(Any, gateway),
        event_sink=connectors._on_runtime_event,
        session_id="session-1",
    )
    catalog = ResolvedConnectorCatalog(
        revision="rev-1",
        connectors=(
            ResolvedConnector(
                raw_id="raw-linear",
                alias="linear",
                display_name="Linear",
                ready=True,
                auth_action="oauth",
                tools=(
                    ResolvedConnectorTool(
                        raw_name="search",
                        description="Search",
                        input_schema={"type": "object", "properties": {}},
                    ),
                ),
            ),
        ),
    )
    selection = ResolvedConnectorSelection(
        selection_revision="sel-1",
        enable_connectors=True,
        implicit_source_enabled=True,
        connector_settings=(),
        enabled_tools=(),
        disabled_tools=(),
    )
    connectors._catalog = catalog
    connectors._selection = selection
    connectors._provided_names = ProvidedToolNames()
    connectors._lock = asyncio.Lock()
    connectors._configured = False

    with pytest.raises(McpSourceUnavailableError, match="token expired"):
        await connectors.call_tool(_call_request("linear"))
    assert [s.status for s in (await connectors.read()).sources] == ["needs_auth"]

    fresh_catalog = ResolvedConnectorCatalog(
        revision="rev-2", connectors=catalog.connectors
    )
    recovered = await connectors.reconfigure(
        fresh_catalog, selection, push_to_core=True
    )
    assert [s.status for s in recovered.sources] == ["connected"]
    await connectors.aclose()
