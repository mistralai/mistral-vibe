from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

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
from mistralai_vibe_local_harness.vibe._mcp_before_call import (
    BeforeCallStep,
    before_call_note,
)
from mistralai_vibe_local_harness.vibe._mcp_models import MCPNormalizedResult
import mistralai_vibe_local_harness.vibe._mcp_transport as mcp_transport
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from tests.stubs.fake_platform_credentials import FakePlatformCredentials
from vibe.app_server._target_connectors import (
    CONNECTOR_SOURCE_REF_PREFIX,
    TargetSessionConnectors,
)
from vibe.app_server._target_session_store import _SessionConnectorHost
from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext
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


def _linear_catalog() -> ResolvedConnectorCatalog:
    return ResolvedConnectorCatalog(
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


def _linear_selection() -> ResolvedConnectorSelection:
    return ResolvedConnectorSelection(
        selection_revision="sel-1",
        enable_connectors=True,
        implicit_source_enabled=True,
        connector_settings=(),
        enabled_tools=(),
        disabled_tools=(),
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
    connectors._catalog = _linear_catalog()
    connectors._selection = _linear_selection()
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


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        pytest.param(
            {"call_source": "vibe_code", "message_id": "message-1"},
            {"call_source": "vibe_code"},
            id="attributed",
        ),
        pytest.param({}, None, id="unattributed"),
    ],
)
async def test_connector_call_sends_the_session_model_call_metadata(
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, str],
    expected: dict[str, str] | None,
) -> None:
    """*Prepare*: Session connectors built with the metadata of the Session's
      model calls, and a gateway transport that records its request headers.
    *Do*: Call a connector tool.
    *Assert*: The gateway request sends that metadata in the metadata header,
      without the ``message_id`` of one model call, and no metadata header when
      the Session has none.
    """
    # Prepare
    sent: list[dict[str, str]] = []

    async def call_http(_server: object, authorization: Any, **_: object) -> Any:
        sent.append(dict(authorization.headers))
        return MCPNormalizedResult(content=())

    monkeypatch.setattr(mcp_transport, "call_http", call_http)
    context = Mock(
        spec=UnifiedSessionContext,
        connector_base_url="https://api.mistral.ai",
        mcp_enable_system_trust_store=False,
        mcp_client_certificate=None,
        mcp_user_agent=None,
        http_transport_pool=None,
        connector_catalog=None,
        connector_selection=None,
        provided_names=ProvidedToolNames(),
        platform_credentials=FakePlatformCredentials(),
        config_orchestrator=FakeConfigOrchestrator(build_test_vibe_config()),
    )
    connectors = TargetSessionConnectors(context, "session-1", lambda: metadata)
    connectors._catalog = _linear_catalog()
    connectors._selection = _linear_selection()

    # Do
    await connectors.call_tool(_call_request("linear"))
    await connectors.aclose()

    # Assert
    assert len(sent) == 1
    if expected is None:
        assert "x-metadata" not in sent[0]
    else:
        assert json.loads(sent[0]["x-metadata"]) == expected


def _source(
    alias: str, status: str, *, tools: bool = False, enabled: bool = True
) -> ConnectorSourceState:
    tool = ConnectorToolDescriptor(
        raw_connector_id=f"raw-{alias}",
        alias=alias,
        remote_name="search",
        group_name=f"connector_{alias}",
        programmatic_name="search",
        display_name="Search",
        description="Search",
        input_schema={"type": "object", "properties": {}},
        enabled=enabled,
    )
    return ConnectorSourceState(
        raw_id=f"raw-{alias}",
        alias=alias,
        display_name=alias.title(),
        status=cast(Any, status),
        tools=(tool,) if tools else (),
    )


def _allowlist(connectors: TargetSessionConnectors) -> list[str] | None:
    agent = connectors.agent_configuration()
    api = connectors.api_configuration()
    if agent is None or api is None:
        assert agent is None
        assert api is None
        return None
    agent_ids = agent.selection.model_dump(by_alias=False)["connector_ids"]
    assert api.selection.model_dump(by_alias=False)["connector_ids"] == agent_ids
    return agent_ids


async def test_configuration_lists_only_connectors_with_tools_to_mount() -> None:
    connectors = _target_connectors(
        _source("linear", "needs_auth"),
        _source("down", "unavailable"),
        _source("disabled", "disabled"),
        _source("empty", "connected"),
        _source("muted", "connected", tools=True, enabled=False),
        _source("setup", "needs_setup", tools=True),
        _source("connect", "needs_connect", tools=True),
    )

    assert _allowlist(connectors) is None


async def test_configuration_follows_a_connector_that_signs_in() -> None:
    signed_out = _target_connectors(
        _source("github", "connected", tools=True),
        _source("linear", "needs_auth", tools=True),
        _source("down", "unavailable"),
    )
    signed_in = _target_connectors(
        _source("github", "connected", tools=True),
        _source("linear", "connected", tools=True),
        _source("down", "unavailable"),
    )

    assert _allowlist(signed_out) == ["github"]
    assert _allowlist(signed_in) == ["github", "linear"]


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
    assert await connectors.list_connectors(MistralConnectorConfiguration()) == []
    assert connectors.agent_configuration() is None

    fresh_catalog = ResolvedConnectorCatalog(
        revision="rev-2", connectors=catalog.connectors
    )
    recovered = await connectors.reconfigure(
        fresh_catalog, selection, push_to_core=True
    )
    assert [s.status for s in recovered.sources] == ["connected"]
    await connectors.aclose()


async def test_listing_offers_only_connectors_with_tools_to_mount() -> None:
    connectors = _target_connectors(
        _source("github", "connected", tools=True),
        _source("linear", "needs_auth", tools=True),
        _source("down", "unavailable"),
        _source("setup", "needs_setup", tools=True),
        _source("connect", "needs_connect", tools=True),
        _source("muted", "connected", tools=True, enabled=False),
        _source("disabled", "disabled"),
    )

    listed = await connectors.list_connectors(MistralConnectorConfiguration())

    assert isinstance(listed, list)
    assert [descriptor.id for descriptor in listed] == ["github"]


@pytest.mark.parametrize(
    ("code", "step", "msg", "no_retry"),
    [
        pytest.param("connector_gateway_failed", "tools/list", "err.", False, id="pre"),
        pytest.param("connector_not_found", "initialize", "", True, id="not-found"),
        pytest.param("connector_gateway_failed", None, "err", False, id="in-call"),
        pytest.param("connector_authorization_required", None, "err", False, id="auth"),
    ],
)
async def test_call_tool_surfaces_before_call_note(
    code: str, step: BeforeCallStep | None, msg: str, no_retry: bool
) -> None:
    conn = _target_connectors(_source("github", "connected", tools=True))
    conn._runtime.execute = AsyncMock(
        side_effect=ConnectorRuntimeFailure(code, msg, before_call_step=step)
    )
    conn._runtime.publish_pending_authorization = (publish := AsyncMock())
    with pytest.raises(McpSourceUnavailableError) as exc:
        await conn.call_tool(_call_request("github", tool="search"))
    note = before_call_note(step, retry_cannot_help=no_retry) if step else None
    base = msg.rstrip(". ")
    assert str(exc.value) == ((f"{base}. {note}" if base else note) if note else msg)
    assert publish.await_count == int(code == "connector_authorization_required")
