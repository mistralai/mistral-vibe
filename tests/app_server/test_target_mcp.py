from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock

from mistralai.vibe.harness.runtime.capabilities.models import (
    McpHostSourceConfiguration,
    McpHttpSourceConfiguration,
    McpSourceConfiguration,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpOAuthRequiredError,
    McpSourceUnavailableError,
    McpToolCallRequest,
)
import pytest

from mistralai_vibe_local_harness.vibe._mcp_before_call import (
    BeforeCallStep,
    before_call_note,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPAuthorizationRequiredSignal,
    MCPHTTPStatusFailure,
    MCPRouteSnapshot,
    MCPRuntimeFailure,
    MCPSourceState,
    MCPToolDescriptor,
    MCPToolGroup,
    MCPToolRoute,
    ResolvedMCPCatalog,
    ResolvedMCPServerConfig,
)
from vibe.app_server._mcp_app_requests import McpAppRequests
from vibe.app_server._runtime_host_port import TARGET_RUNTIME_UNSUPPORTED
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_mcp import TargetSessionMCP
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server._target_session_store import _RuntimeState, _SessionMCPHost
from vibe.app_server._unified_permissions import ProvidedToolNames
from vibe.app_server.protocol import (
    McpAppCallToolParams,
    McpAppReadResourceParams,
    McpAppServerSource,
    ProtocolErrorCode,
)

pytestmark = pytest.mark.asyncio


def _target_mcp(
    *sources: MCPSourceState,
    groups: tuple[MCPToolGroup, ...] = (),
    routes: dict[tuple[str, str], MCPToolRoute] | None = None,
    configured: bool = True,
) -> TargetSessionMCP:
    snapshot = MCPRouteSnapshot(
        catalog_revision="rev",
        route_revision="rev",
        groups=groups,
        routes=routes or {},
        sources=sources,
    )
    mcp = object.__new__(TargetSessionMCP)
    mcp._catalog = ResolvedMCPCatalog(revision="rev", servers=())
    mcp.on_auth_required = None
    mcp._runtime = cast(
        Any,
        SimpleNamespace(
            snapshot=snapshot,
            discovery_due=False,
            reconfigure=AsyncMock(return_value=snapshot),
            execute=AsyncMock(),
            server_tools=AsyncMock(
                return_value=tuple(t for g in groups for t in g.tools)
            ),
        ),
    )
    mcp._provided_names = ProvidedToolNames()
    mcp._lock = asyncio.Lock()
    mcp._configured = configured
    return mcp


def _host_source(name: str = "demo") -> McpHostSourceConfiguration:
    return McpHostSourceConfiguration(
        id=name, name=name, namespace=f"mcp_{name}", source_ref=name
    )


def _call_request(
    source: McpSourceConfiguration, tool: str = "ping"
) -> McpToolCallRequest:
    return McpToolCallRequest(
        action_id="a1",
        turn_id="t1",
        call_id="c1",
        source=source,
        remote_tool_name=tool,
        arguments={},
    )


@pytest.mark.parametrize(
    ("sources", "exc", "match"),
    [
        ((), McpSourceUnavailableError, "not configured"),
        (
            (MCPSourceState(name="demo", status="unavailable", error="boom"),),
            McpSourceUnavailableError,
            "unavailable.*boom",
        ),
    ],
)
async def test_list_tools_errors(
    sources: tuple[MCPSourceState, ...], exc: type[Exception], match: str
) -> None:
    mcp = _target_mcp(*sources)
    with pytest.raises(exc, match=match):
        await mcp.list_tools(_host_source("demo"))
    cast(AsyncMock, mcp._runtime.reconfigure).assert_not_awaited()


@pytest.mark.parametrize("status", ["enabled", "needs_auth"])
async def test_list_tools_with_no_group_returns_empty_catalog(
    status: Literal["enabled", "needs_auth"],
) -> None:
    mcp = _target_mcp(MCPSourceState(name="demo", status=status))
    catalog = await mcp.list_tools(_host_source("demo"))
    assert catalog.tools == []


async def test_call_tool_and_non_host_source_errors() -> None:
    mcp = _target_mcp(MCPSourceState(name="demo", status="connected"))
    with pytest.raises(McpSourceUnavailableError, match="has no tool 'missing'"):
        await mcp.call_tool(_call_request(_host_source("demo"), tool="missing"))

    http = McpHttpSourceConfiguration(
        id="demo", name="demo", namespace="mcp_demo", url="https://example.invalid/mcp"
    )
    with pytest.raises(ValueError, match="host MCP sources only"):
        await mcp.list_tools(http)
    with pytest.raises(ValueError, match="host MCP sources only"):
        await mcp.call_tool(_call_request(http))


@pytest.mark.parametrize("store", [{}, {"s1": _RuntimeState(mcp=None)}])
async def test_session_mcp_host_closed_session(store: dict[str, _RuntimeState]) -> None:
    host = _SessionMCPHost(store, "s1")
    with pytest.raises(McpSourceUnavailableError, match="is not open"):
        await host.list_tools(_host_source("demo"))
    with pytest.raises(McpSourceUnavailableError, match="is not open"):
        await host.call_tool(_call_request(_host_source("demo")))


async def test_target_session_mcp_apps_refusals() -> None:
    session = TargetRuntimeSession.__new__(TargetRuntimeSession)
    tool = MCPToolDescriptor(
        server_name="srv",
        remote_name="run",
        group_name="mcp_srv",
        programmatic_name="run",
        display_name="run",
        description="Run",
        input_schema={"type": "object"},
        output_schema=None,
        annotations=None,
        enabled=True,
        app_visible=True,
    )
    session.mcp = _target_mcp(
        MCPSourceState(name="srv", status="connected"),
        groups=(MCPToolGroup(name="mcp_srv", description="", tools=(tool,)),),
    )
    source = McpAppServerSource(server="srv", fingerprint="fp")

    async def _passthrough(coro: Any) -> Any:
        return await coro

    requests = McpAppRequests(
        session=session,
        app_source=lambda name: source if name == "srv" else None,
        contacted_source=lambda _server: source,
        approval=lambda _name: "allow",
        harness_call=_passthrough,
    )
    for call in (
        session.read_mcp_resource(
            server_name="srv", uri="ui://app", admit=lambda _: None
        ),
        session.gate_mcp_app_tool_call(
            server_name="srv", remote_name="run", arguments={}
        ),
        session.call_mcp_server_tool(
            server_name="srv",
            remote_name="run",
            arguments={},
            admit=lambda _s, _t: None,
        ),
        requests.read_resource(
            McpAppReadResourceParams(session_id="sess-1", server="srv", uri="ui://app")
        ),
        requests.call_tool(
            McpAppCallToolParams(
                session_id="sess-1", server="srv", tool_name="run", arguments={}
            )
        ),
    ):
        with pytest.raises(SessionBackendError) as exc_info:
            await call
        err = exc_info.value
        assert err.code == ProtocolErrorCode.NOT_IMPLEMENTED
        assert err.data == {
            "code": "mcp_app_unavailable",
            "reason": TARGET_RUNTIME_UNSUPPORTED,
        }
        assert err.expected is True


async def test_colliding_servers_keep_their_namespaces_while_one_is_undiscovered() -> (
    None
):
    # Prepare: `my-api` and `my_api` both normalize to `mcp_my_api`. Only
    # `my-api` is discovered, so the inner runtime's snapshot groups its tools
    # under the plain `mcp_my_api`.
    tool = MCPToolDescriptor(
        server_name="my-api",
        remote_name="search",
        group_name="mcp_my_api",
        programmatic_name="search",
        display_name="my-api_search",
        description="Search",
        input_schema={"type": "object"},
        output_schema=None,
        annotations=None,
        enabled=True,
    )
    group = MCPToolGroup(name="mcp_my_api", description="", tools=(tool,))
    mcp = _target_mcp(groups=(group,))
    mcp._catalog = ResolvedMCPCatalog(
        revision="rev",
        servers=tuple(
            ResolvedMCPServerConfig(name=name, transport="stdio", command="server")
            for name in ("my-api", "my_api")
        ),
    )

    # Do
    sources = mcp.sources()
    mcp._register_names(mcp._runtime.snapshot)

    # Assert: each server keeps its digest-suffixed namespace, and the per-tool
    # permission name follows the namespace the target runtime gates by.
    assert {name: s.namespace for name, s in sources.items()} == {
        "my-api": "mcp_my_api_20a3b7ec",
        "my_api": "mcp_my_api_161da328",
    }
    assert mcp._provided_names.resolve("mcp_my_api_20a3b7ec.search") == "my-api_search"
    assert mcp._provided_names.resolve("mcp_my_api.search") == "mcp_my_api.search"


async def test_initial_read_configures_with_cached_only() -> None:
    mcp = _target_mcp(configured=False)
    await mcp.read()
    reconfigure = cast(AsyncMock, mcp._runtime.reconfigure)
    reconfigure.assert_awaited_once_with(
        mcp._catalog, force_remote_discovery=False, push_to_core=False, cached_only=True
    )


async def test_on_runtime_event_forwards_auth_required_signal() -> None:
    mcp = _target_mcp()
    received: list[MCPAuthorizationRequiredSignal] = []
    mcp.on_auth_required = received.append
    signal = MCPAuthorizationRequiredSignal(
        server_name="demo",
        reason="rejected",
        descriptor_revision="rev-1",
        observed_connection_revision="conn-1",
    )
    mcp._on_runtime_event(signal)
    mcp._on_runtime_event(object())
    assert received == [signal]


@pytest.mark.parametrize(
    ("spec", "step", "exc_type", "no_retry"),
    [
        pytest.param(
            "mcp_authorization_required", None, McpOAuthRequiredError, False, id="auth"
        ),
        pytest.param(
            "mcp_runtime_closed", None, McpSourceUnavailableError, False, id="closed"
        ),
        pytest.param(
            "mcp_unknown_route", None, McpSourceUnavailableError, False, id="unknown"
        ),
        pytest.param(503, "tools/list", McpSourceUnavailableError, False, id="503-pre"),
        pytest.param(403, "initialize", McpSourceUnavailableError, True, id="403-pre"),
        pytest.param(404, "initialize", McpSourceUnavailableError, True, id="404-pre"),
        pytest.param(503, None, McpSourceUnavailableError, False, id="503-in-call"),
    ],
)
async def test_call_tool_translates_runtime_failure(
    spec: str | int,
    step: BeforeCallStep | None,
    exc_type: type[Exception],
    no_retry: bool,
) -> None:
    tool = MCPToolDescriptor(
        server_name="demo",
        remote_name="ping",
        group_name="mcp_demo",
        programmatic_name="ping",
        display_name="ping",
        description="Ping",
        input_schema={"type": "object"},
        output_schema=None,
        annotations=None,
        enabled=True,
    )
    route = MCPToolRoute(
        group_name="mcp_demo",
        tool_name="ping",
        descriptor=tool,
        server_fingerprint="fp",
    )
    mcp = _target_mcp(
        MCPSourceState(name="demo", status="connected"),
        routes={("mcp_demo", "ping"): route},
    )
    failure = (
        MCPHTTPStatusFailure(spec, "failed")
        if isinstance(spec, int)
        else MCPRuntimeFailure(spec, "failed")
    )
    failure.before_call_step = step
    cast(AsyncMock, mcp._runtime.execute).side_effect = failure
    with pytest.raises(exc_type) as exc_info:
        await mcp.call_tool(_call_request(_host_source("demo"), tool="ping"))
    note = before_call_note(step, retry_cannot_help=no_retry) if step else None
    assert type(exc_info.value) is exc_type
    assert str(exc_info.value) == (f"failed. {note}" if note else "failed")


async def test_pre_subscribe_auth_required_signals_are_buffered_until_subscribe() -> (
    None
):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from mistralai_vibe_local_harness.vibe._connector_models import (
        ConnectorAuthorizationRequiredSignal,
    )
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        _HostShell,
    )

    adapter = UnifiedHarnessBackendAdapter.__new__(UnifiedHarnessBackendAdapter)
    adapter._session = cast(Any, SimpleNamespace(session_id="sess-auth"))
    adapter._event_id = 0
    adapter._closed = False
    adapter._events_subscribed = False
    adapter._events_condition = asyncio.Condition()
    adapter._pending_auth_events = []
    adapter._auth_projection_tasks = set()
    adapter._host_shell = _HostShell(controller=cast(Any, None))
    refreshed = asyncio.Event()
    connector_state = object()

    async def _read_connectors() -> object:
        return connector_state

    adapter.read_connectors = _read_connectors  # type: ignore[method-assign]
    update_projection = MagicMock(side_effect=lambda _s: refreshed.set())
    adapter._update_connector_projection = update_projection  # type: ignore[method-assign]

    mcp_signal = MCPAuthorizationRequiredSignal(
        server_name="demo",
        reason="rejected",
        descriptor_revision="rev-1",
        observed_connection_revision="conn-1",
    )
    connector_signal = ConnectorAuthorizationRequiredSignal(
        alias="github",
        raw_connector_id="conn-gh",
        accepted_catalog_revision="cat-1",
        reason="needs_auth",
        action="oauth",
    )
    adapter._publish_auth_required(mcp_signal)
    adapter._publish_auth_required(connector_signal)

    # Not yet subscribed: nothing on the queue, both buffered.
    assert adapter._host_shell.queue.empty()
    assert adapter._host_shell.pending == 0
    assert len(adapter._pending_auth_events) == 2

    await asyncio.wait_for(refreshed.wait(), timeout=2.0)
    update_projection.assert_called_once_with(connector_state)

    # Once subscribed, both buffered signals are flushed onto the queue in order.
    await adapter._mark_events_subscribed()
    assert adapter._pending_auth_events == []
    assert adapter._host_shell.pending == 2
    first = adapter._host_shell.queue.get_nowait()
    second = adapter._host_shell.queue.get_nowait()
    assert first.method == "mcp_catalog/authRequired"
    assert second.method == "connector_catalog/authRequired"
