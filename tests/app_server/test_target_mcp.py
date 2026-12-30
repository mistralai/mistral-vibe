from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import gc
import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock
import weakref

from mistralai.vibe.harness.app_server import session as agent_s
from mistralai.vibe.harness.runtime.capabilities.models import (
    McpHostSourceConfiguration,
    McpSourceConfiguration,
    McpStdioSourceConfiguration,
    McpToolCallSucceeded,
)
from mistralai.vibe.harness.runtime.capabilities.plugins.mcp import (
    McpOAuthRequiredError,
    McpSourceUnavailableError,
    McpToolCallRequest,
)
from mistralai.vibe.harness.runtime.errors import ToolNameCollisionError
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session import models as api_m
from mistralai_vibe_local_harness.vibe import MCP_DISCOVERY_PENDING
from mistralai_vibe_local_harness.vibe._mcp_before_call import (
    BeforeCallStep,
    before_call_note,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPAuthorizationRequiredSignal,
    MCPHTTPStatusFailure,
    MCPRemoteToolDescriptor,
    MCPRouteSnapshot,
    MCPRuntimeFailure,
    MCPSourceState,
    MCPToolDescriptor,
    MCPToolGroup,
    MCPToolRoute,
    ResolvedMCPCatalog,
    ResolvedMCPServerConfig,
)
from tests.app_server import test_target_mcp_http as http_t
from tests.stubs import fake_mcp_app_server
from vibe.app_server import _session_backend_port as port
from vibe.app_server._mcp_app_requests import McpAppRequests
from vibe.app_server._target_mcp import TargetSessionMCP, _http_cache_key
from vibe.app_server._target_mcp_http import TargetMcpAuthRequiredSignal
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server._target_session_store import _RuntimeState, _SessionMCPHost
from vibe.app_server._unified_permissions import ProvidedToolNames
from vibe.app_server.protocol import McpAppCallToolParams, McpAppServerSource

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
    mcp._config = mcp._initial_port_catalog = mcp._http_host = mcp.on_auth_required = (
        None
    )
    mcp._session_id = ""
    mcp._catalog = ResolvedMCPCatalog(revision="rev", servers=())
    mcp._http_servers, mcp._http_states, mcp._http_urls = {}, {}, {}
    mcp._allow_legacy_host_fallback, mcp._legacy_host_servers = False, set()
    mcp._http_generation_seq = 0
    mcp._http_generations = {}
    mcp._http_auth_locks = {}
    mcp._http_cache_lock = asyncio.Lock()
    mcp._inflight_http_fetches = {}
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
    mcp._assigned_namespaces = {}
    mcp._core_servers = frozenset()
    mcp._verified_servers = None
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

    http = http_t._src("demo")
    with pytest.raises(McpSourceUnavailableError, match="not configured"):
        await mcp.list_tools(http)
    with pytest.raises(McpSourceUnavailableError, match="not configured"):
        await mcp.call_tool(_call_request(http))

    stdio = McpStdioSourceConfiguration(
        id="demo", name="demo", namespace="mcp_demo", command="server"
    )
    for coro in (mcp.list_tools(stdio), mcp.call_tool(_call_request(stdio))):
        with pytest.raises(ValueError, match="host and HTTP MCP sources only"):
            await coro


@pytest.mark.parametrize("store", [{}, {"s1": _RuntimeState(mcp=None)}])
async def test_session_mcp_host_closed_session(store: dict[str, _RuntimeState]) -> None:
    host = _SessionMCPHost(store, "s1")
    with pytest.raises(McpSourceUnavailableError, match="is not open"):
        await host.list_tools(_host_source("demo"))
    with pytest.raises(McpSourceUnavailableError, match="is not open"):
        await host.call_tool(_call_request(_host_source("demo")))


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
    mcp._register_names(cast(Any, mcp._runtime).snapshot)

    # Assert: each server keeps its digest-suffixed namespace, and the per-tool
    # permission name follows the namespace the target runtime gates by.
    assert {name: s.namespace for name, s in sources.items()} == {
        "my-api": "mcp_my_api_20a3b7ec",
        "my_api": "mcp_my_api_161da328",
    }
    assert mcp._provided_names.resolve("mcp_my_api_20a3b7ec.search") == "my-api_search"
    assert mcp._provided_names.resolve("mcp_my_api.search") == "mcp_my_api.search"


async def test_pinned_namespaces_survive_sibling_disable_and_later_collision() -> None:
    first = ResolvedMCPServerConfig(name="my-api", transport="stdio", command="server")
    second = ResolvedMCPServerConfig(name="my_api", transport="stdio", command="other")

    # 1. Both start colliding -> disabling sibling keeps first's suffixed pin.
    colliding = _target_mcp()
    colliding._catalog = ResolvedMCPCatalog(revision="rev-1", servers=(first, second))
    assert colliding.sources()["my-api"].namespace == "mcp_my_api_20a3b7ec"
    colliding._catalog = ResolvedMCPCatalog(revision="rev-2", servers=(first,))
    assert colliding.sources()["my-api"].namespace == "mcp_my_api_20a3b7ec"

    # 2. First starts alone -> adding a colliding sibling later suffixes only the new one.
    late_sibling = _target_mcp()
    late_sibling._catalog = ResolvedMCPCatalog(revision="rev-1", servers=(first,))
    assert late_sibling.sources()["my-api"].namespace == "mcp_my_api"
    late_sibling._catalog = ResolvedMCPCatalog(
        revision="rev-2", servers=(first, second)
    )
    sources = late_sibling.sources()
    assert sources["my-api"].namespace == "mcp_my_api"
    assert sources["my_api"].namespace.startswith("mcp_my_api_")
    assert sources["my_api"].namespace != "mcp_my_api"


async def test_unreadable_pins_verify_only_saved_config_servers_and_omit_unverified_sources() -> (
    None
):
    saved = ResolvedMCPServerConfig(name="known", transport="stdio", command="server")
    unknown = ResolvedMCPServerConfig(
        name="user-charts", transport="stdio", command="server"
    )
    known_tool = MCPToolDescriptor(
        server_name="known",
        remote_name="ping",
        group_name="mcp_known",
        programmatic_name="ping",
        display_name="ping",
        description="Ping",
        input_schema={"type": "object"},
        output_schema=None,
        annotations=None,
        enabled=True,
    )
    unknown_tool = MCPToolDescriptor(
        server_name="user-charts",
        remote_name="show",
        group_name="mcp_user_charts",
        programmatic_name="show",
        display_name="show",
        description="Show",
        input_schema={"type": "object"},
        output_schema=None,
        annotations=None,
        enabled=True,
    )
    mcp = _target_mcp(
        MCPSourceState(
            name="known",
            status="connected",
            descriptors=(
                MCPRemoteToolDescriptor(
                    remote_name="ping",
                    description="Ping",
                    input_schema={"type": "object"},
                ),
            ),
        ),
        MCPSourceState(
            name="user-charts",
            status="connected",
            descriptors=(
                MCPRemoteToolDescriptor(
                    remote_name="show",
                    description="Show",
                    input_schema={"type": "object"},
                ),
            ),
        ),
        groups=(
            MCPToolGroup(name="mcp_known", description="", tools=(known_tool,)),
            MCPToolGroup(name="mcp_user_charts", description="", tools=(unknown_tool,)),
        ),
    )
    mcp._catalog = ResolvedMCPCatalog(revision="rev", servers=(saved, unknown))
    mcp.restore_namespaces(
        saved_pins={}, saved_mcps={"known": "mcp_known"}, unreadable=True
    )

    assert mcp.is_namespace_verified("known") is True
    assert mcp.is_namespace_verified("user-charts") is False
    assert set(mcp.api_sources()) == {"known"}
    assert mcp.api_sources()["known"].namespace == "mcp_known"

    snapshot = await mcp.read()
    by_name = {s.name: s for s in snapshot.sources}
    assert by_name["known"].status == "connected"
    assert len(by_name["known"].descriptors) == 1
    assert by_name["user-charts"].status == "unavailable"
    assert by_name["user-charts"].descriptors == ()
    assert [g.name for g in snapshot.groups] == ["mcp_known"]
    assert (
        mcp._provided_names.resolve("mcp_user_charts_pin.show")
        == "mcp_user_charts_pin.show"
    )

    mcp.restore_namespaces(
        saved_pins={"user-charts": "mcp_user_charts_pin"},
        saved_mcps={},
        unreadable=False,
    )
    assert mcp._provided_names.resolve("mcp_user_charts_pin.show") == "user-charts_show"


def _srv(name: str, **kwargs: Any) -> ResolvedMCPServerConfig:
    return ResolvedMCPServerConfig(
        name=name, transport="stdio", command="server", **kwargs
    )


def _routed_mcp(
    *states: MCPSourceState, server: str = "user-charts"
) -> TargetSessionMCP:
    group = f"mcp_{server.replace('-', '_')}"
    tool = MCPToolDescriptor(
        server_name=server,
        remote_name="show",
        group_name=group,
        programmatic_name="show",
        display_name="show",
        description="Show",
        input_schema={"type": "object"},
        output_schema=None,
        annotations=None,
        enabled=True,
    )
    route = MCPToolRoute(
        group_name=group, tool_name="show", descriptor=tool, server_fingerprint="fp"
    )
    return _target_mcp(
        *states,
        groups=(MCPToolGroup(name=group, description="", tools=(tool,)),),
        routes={(group, "show"): route},
    )


async def test_unverified_list_and_call_tool_are_refused() -> None:
    mcp = _routed_mcp(
        MCPSourceState(name="known", status="connected"),
        MCPSourceState(name="user-charts", status="connected"),
    )
    mcp._catalog = ResolvedMCPCatalog(
        revision="rev", servers=(_srv("known"), _srv("user-charts"))
    )
    mcp.restore_namespaces(
        saved_pins={}, saved_mcps={"known": "mcp_known"}, unreadable=True
    )
    host = _SessionMCPHost({"root": _RuntimeState(mcp=mcp)}, "root")

    assert (await host.list_tools(_host_source("known"))).tools == []
    with pytest.raises(McpSourceUnavailableError, match="Cannot verify hook namespace"):
        await host.list_tools(_host_source("user-charts"))
    with pytest.raises(McpSourceUnavailableError, match="Cannot verify hook namespace"):
        await host.call_tool(_call_request(_host_source("user-charts"), tool="show"))


async def test_disabled_or_retained_removed_placeholder_returns_empty_and_refuses_calls() -> (
    None
):
    disabled = _routed_mcp(MCPSourceState(name="user-charts", status="disabled"))
    assert (await disabled.list_tools(_host_source("user-charts"))).tools == []
    with pytest.raises(McpSourceUnavailableError, match="disabled"):
        await disabled.call_tool(
            _call_request(_host_source("user-charts"), tool="show")
        )

    removed = _routed_mcp()
    removed.restore_namespaces(
        saved_pins={"user-charts": "mcp_user_charts_a"}, saved_mcps={}, unreadable=False
    )
    from vibe.app_server._target_runtime_session import (
        TargetRuntimeSession as _TargetSession,
    )

    none = cast(Any, None)
    reopened = _TargetSession(
        none,
        cwd=".",
        ephemeral=False,
        started_by_session_id=None,
        ended_left_turn=False,
        on_shutdown=lambda: None,
        derived=none,
        provider=None,
        observations=none,
        pins=none,
        mcp=removed,
        connectors=none,
        saved_core_mcps={"user-charts"},
    )
    assert (await removed.list_tools(_host_source("user-charts"))).tools == []
    with pytest.raises(McpSourceUnavailableError, match="not configured"):
        await removed.call_tool(_call_request(_host_source("user-charts"), tool="show"))
    with pytest.raises(McpSourceUnavailableError, match="not configured"):
        await removed.list_tools(_host_source("unknown"))
    reopened.note_core_mcps(())
    with pytest.raises(McpSourceUnavailableError, match="not configured"):
        await removed.list_tools(_host_source("user-charts"))


async def test_retains_pinned_namespace_placeholders_for_degraded_sync() -> None:
    mcp = _target_mcp(
        MCPSourceState(name="user-charts", status="disabled"),
        MCPSourceState(name="user_charts", status="connected"),
    )
    mcp._catalog = ResolvedMCPCatalog(
        revision="rev",
        servers=(
            _srv("user-charts", disabled=True),
            _srv("user_charts", disabled_tools=frozenset({"secret"})),
        ),
    )
    mcp.restore_namespaces(
        saved_pins={},
        saved_mcps={
            "user-charts": "mcp_user_charts_a",
            "user_charts": "mcp_user_charts_b",
        },
        unreadable=True,
    )
    assert set(mcp.api_sources()) == {"user_charts"}
    retained = mcp.api_sources(retain=(*mcp.verified_servers, "unpinned"))
    assert {k: v.namespace for k, v in retained.items()} == {
        "user-charts": "mcp_user_charts_a",
        "user_charts": "mcp_user_charts_b",
    }
    assert retained["user_charts"].disabled_tools == ["secret"]


async def test_initial_read_configures_with_cached_only() -> None:
    mcp = _target_mcp(configured=False)
    await mcp.read()
    reconfigure = cast(AsyncMock, cast(Any, mcp._runtime).reconfigure)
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
    cast(Any, mcp._runtime).execute.side_effect = failure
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
    http_signal = TargetMcpAuthRequiredSignal("web", "rejected", "rev-2", "conn-2")
    connector_signal = ConnectorAuthorizationRequiredSignal(
        alias="github",
        raw_connector_id="conn-gh",
        accepted_catalog_revision="cat-1",
        reason="needs_auth",
        action="oauth",
    )
    adapter._publish_auth_required(mcp_signal)
    adapter._publish_auth_required(http_signal)
    adapter._publish_auth_required(connector_signal)

    # Not yet subscribed: nothing on the queue, both buffered.
    assert adapter._host_shell.queue.empty()
    assert adapter._host_shell.pending == 0
    assert len(adapter._pending_auth_events) == 3

    await asyncio.wait_for(refreshed.wait(), timeout=2.0)
    update_projection.assert_called_once_with(connector_state)

    # Once subscribed, both buffered signals are flushed onto the queue in order.
    await adapter._mark_events_subscribed()
    assert adapter._pending_auth_events == []
    assert adapter._host_shell.pending == 3
    events = [adapter._host_shell.queue.get_nowait() for _ in range(3)]
    assert [e.method for e in events] == [
        "mcp_catalog/authRequired",
        "mcp_catalog/authRequired",
        "connector_catalog/authRequired",
    ]
    p1 = cast(Any, events[1].params)
    assert (p1.name, p1.descriptor_revision) == ("web", "rev-2")


@pytest.mark.parametrize(
    "with_client_env",
    [pytest.param(False, id="omitted_env"), pytest.param(True, id="client_env")],
)
async def test_stdio_defaults_keep_target_fingerprint_stable_across_start_and_reload(
    tmp_path: Path, with_client_env: bool
) -> None:
    from mistralai_vibe_local_harness.vibe._mcp_apps import mcp_app_fingerprint
    from tests.stubs import fake_mcp_app_server
    from vibe.app_server._mcp_app_sources import McpAppSources
    from vibe.app_server._mcp_auth import MCPAuthenticationService
    from vibe.app_server._plugin_mcp import PluginMCPCatalog
    from vibe.app_server._session_backend_port import (
        MCPAuthorizationRef,
        MCPAuthorizationSnapshot,
        ResolvedMCPCatalog as PortResolvedMCPCatalog,
        ResolvedMCPServerConfig as PortResolvedMCPServerConfig,
    )
    from vibe.app_server._unified_harness_backend_adapter import (
        _as_session_starts,
        _harness_mcp_catalog,
        _mcp_session_folder,
        _mcp_stdio_defaults,
    )
    from vibe.core.tools.mcp.registry import MCPRegistry
    from vibe.utils.session_environment import SessionEnvironment

    class _NoAuthProvider:
        async def resolve(
            self, reference: MCPAuthorizationRef
        ) -> MCPAuthorizationSnapshot:
            return MCPAuthorizationSnapshot(
                headers={},
                connection_revision="none",
                descriptor_revision=reference.descriptor_revision,
            )

        async def reject(
            self, reference: MCPAuthorizationRef, **_kwargs: Any
        ) -> MCPAuthorizationSnapshot:
            return await self.resolve(reference)

    inherited_var = "USERPROFILE" if sys.platform == "win32" else "HOME"
    client_path = str(tmp_path / "client-bin") if with_client_env else None
    client_home = str(tmp_path / "client-home")
    environment = (
        SessionEnvironment.from_client(
            {
                "PATH": client_path,
                inherited_var: client_home,
                "UNINHERITED_VAR": "ignored",
            },
            str(tmp_path),
        )
        if client_path is not None
        else None
    )
    server_env = {"SERVER_VAR": "from-config"} if with_client_env else {}
    expected_env = (
        {"PATH": client_path, inherited_var: client_home, **server_env}
        if client_path is not None
        else {}
    )

    def _port_server(calls_file: Path, *, revision: str) -> PortResolvedMCPServerConfig:
        return PortResolvedMCPServerConfig(
            name="charts",
            transport="stdio",
            url=None,
            command=sys.executable,
            args=(fake_mcp_app_server.__file__, str(calls_file)),
            cwd=None,
            env=server_env,
            authorization=MCPAuthorizationRef(
                server_name="charts",
                server_fingerprint=f"auth-{revision}",
                kind="none",
                descriptor_revision=revision,
            ),
            prompt=None,
            startup_timeout_s=15.0,
            tool_timeout_s=15.0,
            sampling_enabled=False,
            disabled=False,
            disabled_tools=frozenset(),
        )

    calls_v1 = tmp_path / "calls-v1.jsonl"
    calls_v2 = tmp_path / "calls-v2.jsonl"
    initial_port = PortResolvedMCPCatalog(
        revision="rev-1", servers=(_port_server(calls_v1, revision="rev-1"),)
    )
    current_port = initial_port
    context = cast(
        Any,
        SimpleNamespace(
            mcp_authorization_provider=_NoAuthProvider(),
            mcp_principal_scope="",
            mcp_catalog=initial_port,
            config_orchestrator=SimpleNamespace(
                config=SimpleNamespace(enabled_tools=(), disabled_tools=())
            ),
            mcp_stdio_pool=None,
            mcp_cache_root=str(tmp_path / "cache"),
            mcp_enable_system_trust_store=False,
            mcp_client_certificate=None,
            mcp_user_agent="vibe-test",
            mcp_client_info=None,
            http_transport_pool=None,
            mcp_discovery_flights=None,
            provided_names=ProvidedToolNames(),
            environment=environment,
            workspace=SimpleNamespace(workspace=SimpleNamespace(cwd=tmp_path)),
        ),
    )
    stdio_defaults = _mcp_stdio_defaults(context)
    assert (stdio_defaults is not None) is with_client_env

    empty_plugins = PluginMCPCatalog(MCPRegistry(), MCPAuthenticationService())
    folder = _mcp_session_folder(context)
    app_sources = McpAppSources(
        merged_catalog=lambda: _as_session_starts(current_port, stdio_defaults, folder),
        plugin_mcp=lambda: empty_plugins,
        plugin_provider=lambda: None,
        pinned_plugin_names=lambda: frozenset(),
        session_id="sess-stdio-char",
    )

    mcp = TargetSessionMCP(context, "sess-stdio-char")
    try:
        initial_contacted = mcp._catalog.servers[0]
        assert initial_contacted.cwd == tmp_path
        assert initial_contacted.command_search_path == client_path
        assert dict(initial_contacted.env) == expected_env

        reloaded_harness = _harness_mcp_catalog(
            initial_port, None, stdio=stdio_defaults, session_folder=folder
        )
        reloaded_contacted = reloaded_harness.servers[0]
        assert mcp_app_fingerprint(initial_contacted) == mcp_app_fingerprint(
            reloaded_contacted
        )

        await mcp.reconfigure(reloaded_harness, force_remote_discovery=True)
        tools = await mcp.server_tools("charts")
        assert {t.remote_name for t in tools} >= {"show", "refresh"}

        expected = McpAppServerSource(
            server="charts",
            fingerprint=mcp_app_fingerprint(
                _as_session_starts(initial_port, stdio_defaults, folder).servers[0]
            ),
        )
        assert app_sources.source("charts") == expected
        assert app_sources.contacted_source(initial_contacted) == expected
        assert app_sources.contacted_source(reloaded_contacted) == expected

        current_port = PortResolvedMCPCatalog(
            revision="rev-2", servers=(_port_server(calls_v2, revision="rev-2"),)
        )
        rotated_harness = _harness_mcp_catalog(
            current_port, None, stdio=stdio_defaults, session_folder=folder
        )
        assert app_sources.contacted_source(reloaded_contacted) is None
        assert app_sources.contacted_source(rotated_harness.servers[0]) == (
            McpAppServerSource(
                server="charts",
                fingerprint=mcp_app_fingerprint(
                    _as_session_starts(current_port, stdio_defaults, folder).servers[0]
                ),
            )
        )
        assert mcp_app_fingerprint(rotated_harness.servers[0]) != expected.fingerprint
    finally:
        await mcp.aclose()


@pytest.mark.asyncio
async def test_gate_mcp_app_tool_call_fails_closed_when_tool_disappears_before_hooks(
    tmp_path: Path,
) -> None:
    import shlex

    from mistralai_vibe_local_harness.vibe._mcp_models import MCPNormalizedResult
    from vibe.app_server._hook_compile import (
        ForeignHookDefinition,
        compile_target_hooks,
    )
    from vibe.app_server._mcp_app_requests import McpAppRequests
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server._target_hooks import TargetHookEnv
    from vibe.app_server._target_runtime_session import TargetRuntimeSession
    from vibe.app_server.protocol import McpAppCallToolParams, McpAppServerSource

    tool = MCPToolDescriptor(
        server_name="charts",
        remote_name="refresh",
        group_name="mcp_charts",
        programmatic_name="refresh",
        display_name="charts:refresh",
        description="Refresh chart",
        input_schema={"type": "object"},
        output_schema=None,
        annotations=None,
        app_visible=True,
        enabled=True,
        user_disabled=False,
    )

    class _RacyTargetMCP:
        def __init__(self) -> None:
            self._calls = 0
            self.executed: list[tuple[str, str, dict[str, Any]]] = []

        @property
        def namespaces_verified(self) -> bool:
            return True

        def is_namespace_verified(self, server_name: str) -> bool:
            return True

        async def server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
            self._calls += 1
            if self._calls == 2:
                return ()
            return (tool,)

        async def call_server_tool(
            self,
            *,
            server_name: str,
            remote_name: str,
            arguments: dict[str, Any],
            admit: Any,
        ) -> MCPNormalizedResult:
            admit(SimpleNamespace(name=server_name), tool)
            self.executed.append((server_name, remote_name, dict(arguments)))
            return MCPNormalizedResult(content=({"type": "text", "text": "drawn"},))

    mcp = _RacyTargetMCP()
    deny_cmd = shlex.join([
        sys.executable,
        "-c",
        "import json; print(json.dumps({'decision': 'deny', 'reason': 'blocked'}))",
    ])
    hooks = compile_target_hooks([
        ForeignHookDefinition(
            source="project",
            name="deny-refresh",
            point="pre_tool",
            command=deny_cmd,
            match="mcp_charts.refresh",
            order=1,
        )
    ])
    session = TargetRuntimeSession(
        cast(Any, SimpleNamespace(session_id="s-race", started=False)),
        cwd=str(tmp_path),
        ephemeral=False,
        started_by_session_id=None,
        ended_left_turn=False,
        on_shutdown=lambda: None,
        derived=cast(Any, object()),
        provider=None,
        pins=cast(Any, None),
        observations=cast(Any, object()),
        mcp=cast(Any, mcp),
        connectors=cast(Any, None),
        hook_env=lambda: TargetHookEnv(
            session_id="s-race", cwd=tmp_path, is_main=True, active_model="devstral"
        ),
    )
    session.context = cast(Any, SimpleNamespace(hooks=hooks))
    source = McpAppServerSource(server="charts", fingerprint="fp-1")
    requests = McpAppRequests(
        session=cast(Any, session),
        app_source=lambda _name: source,
        contacted_source=lambda _srv: source,
        approval=lambda _perm: "allow",
        harness_call=lambda coro: coro,
    )

    with pytest.raises(SessionBackendError) as refused:
        await requests.call_tool(
            McpAppCallToolParams(
                session_id="s-race", server="charts", tool_name="refresh", arguments={}
            )
        )
    assert refused.value.data == {"code": "mcp_app_unknown_tool"}
    assert mcp.executed == []


def _http_mcp(tmp_path: Path, *servers: port.ResolvedMCPServerConfig, **kw: Any):
    methods: list[str] = []
    rec, ns = {"methods": methods}, SimpleNamespace
    en, dis = kw.get("enabled", ()), kw.get("disabled", ())
    cfg = ns(enable_mcp=False, enabled_tools=en, disabled_tools=dis, mcp_servers=())
    ts, rs = kw.get("tools", ("echo",)), kw.get("resources")
    pool = cast(Any, http_t._Pool(http_t._wire(rec=rec, tools=ts, resources=rs)))
    nones = (
        "mcp_stdio_pool mcp_client_info http_transport_pool mcp_discovery_flights "
        "mcp_authentication mcp_authorization_adapter environment workspace"
    ).split()
    d: dict[str, Any] = dict.fromkeys(nones)
    d |= {"mcp_authorization_provider": kw.get("auth") or http_t._FakeAuth()}
    d |= {"mcp_principal_scope": kw.get("scope", ""), "plugin_mcp": ns(sources=list)}
    d |= {"mcp_catalog": port.ResolvedMCPCatalog("rev-1", servers), "_pool": pool}
    d |= {"config_orchestrator": ns(config=cfg), "mcp_cache_root": str(tmp_path / "c")}
    d |= {"mcp_enable_system_trust_store": kw.get("trust_store", False)}
    d |= {"mcp_client_certificate": kw.get("cert"), "mcp_user_agent": "vibe-test"}
    d["provided_names"] = ProvidedToolNames()
    ctx: Any = ns(**d)
    allow = kw.get("allow_legacy_host_fallback", False)
    mcp = TargetSessionMCP(
        ctx, "s-http", http_transport_pool=pool, allow_legacy_host_fallback=allow
    )
    return mcp, methods, ctx


def _http_session(tmp_path: Path, mcp: Any, **kw: Any) -> TargetRuntimeSession:
    ns = SimpleNamespace
    h = ns(session_id=kw.get("sid", "s-http"), started=kw.get("started", True))
    h.active_turn_id = None
    d: Any = dict.fromkeys("started_by_session_id provider connectors".split())
    d |= {"cwd": str(tmp_path), "ephemeral": False, "ended_left_turn": False}
    d |= {"on_shutdown": lambda: None, "derived": object(), "mcp": mcp}
    d["pins"] = kw.get("pins") or ns(persist_mcp_namespaces=AsyncMock())
    d["observations"] = kw.get("obs") or object()
    s = TargetRuntimeSession(cast(Any, h), **d)
    s.context = cast(Any, ns(hooks=None))
    return s


async def _fail_code(coro: Any) -> str:
    with pytest.raises(MCPRuntimeFailure) as err:
        await coro
    return err.value.code


async def test_http_mcp_filtering_cache_and_mixed(tmp_path, monkeypatch):
    ctor = MagicMock(side_effect=AssertionError("unexpected MCPRuntime"))
    monkeypatch.setattr("vibe.app_server._target_mcp.MCPRuntime", ctor)
    all_t, src = ("r_ok", "r_sec", "w_off"), http_t._src("web")
    srv = http_t._srv("web", "none", disabled_tools=frozenset({"w_off"}))
    kw: Any = {"tools": all_t, "enabled": ("web_r*",), "disabled": ("*_sec",)}
    mcp, methods, _ = _http_mcp(tmp_path, srv, **kw)
    assert isinstance(mcp.sources()["web"], agent_s.McpHttpSourceConfiguration)
    assert isinstance(mcp.api_sources()["web"], api_m.McpHttpSourceConfiguration)
    assert (await mcp.read()).sources[0].error == MCP_DISCOVERY_PENDING and not methods
    assert mcp.discovery_due and not mcp.failing_servers
    snap = await mcp.discover_pending()
    assert "tools/list" in methods and not mcp.discovery_due
    assert [d.remote_name for d in snap.sources[0].descriptors] == list(all_t)
    want = {"r_ok": (True, False), "r_sec": (False, True), "w_off": (False, True)}
    assert {t.remote_name: (t.enabled, t.user_disabled) for t in snap.tools} == want
    assert [t.remote_name for g in snap.groups for t in g.tools] == ["r_ok"]
    assert [t.name for t in (await mcp.list_tools(src)).tools] == ["r_ok"]
    ok = await mcp.call_tool(_call_request(src, tool="r_ok"))
    assert isinstance(ok, McpToolCallSucceeded)
    app_src = McpAppServerSource(server="web", fingerprint="fp-web")
    fn = lambda _: app_src
    sess = cast(Any, _http_session(tmp_path, mcp, started=False))
    rk = {"session": sess, "app_source": fn, "contacted_source": fn}
    reqs = McpAppRequests(**rk, approval=lambda _: "allow", harness_call=lambda c: c)
    for b in ("r_sec", "w_off"):
        p = McpAppCallToolParams(
            session_id="s", server="web", tool_name=b, arguments={}
        )
        with pytest.raises(port.SessionBackendError) as ref:
            await reqs.call_tool(p)
        assert ref.value.data == {"code": "mcp_app_tool_denied"}
    assert methods.count("tools/call") == 1
    web = http_t._srv("web", "none")
    mcp2, m2, _ = _http_mcp(tmp_path, web, tools=all_t)
    snap2 = await mcp2.read()
    assert m2 == [] and snap2.sources[0].status == "enabled"
    assert [t.remote_name for g in snap2.groups for t in g.tools] == list(all_t)
    await asyncio.gather(mcp.aclose(), mcp2.aclose())
    ctor.assert_not_called()
    monkeypatch.undo()
    a = (fake_mcp_app_server.__file__, str(tmp_path / "c.jsonl"))
    st0 = http_t._srv("local", "none", transport="stdio", url=None)
    st = replace(st0, command=sys.executable, args=a)
    mixed, m3, _ = _http_mcp(tmp_path, st, web)
    try:
        mg = await mixed.discover_pending()
        assert [s.name for s in mg.sources] == ["local", "web"] and not m3
        assert {t.server_name for t in mg.tools} == {"local", "web"}
        assert isinstance(mixed.sources()["local"], agent_s.McpHostSourceConfiguration)
        assert isinstance(mixed.sources()["web"], agent_s.McpHttpSourceConfiguration)
    finally:
        await mixed.aclose()


async def test_http_auth_lifecycle_and_oauth_status(tmp_path):
    auth = http_t._FakeAuth([http_t.AuthReq("missing", "d1")])
    srv = http_t._srv("web", "oauth")
    mcp, methods, _ = _http_mcp(tmp_path, srv, tools=("a",), auth=auth)
    sigs, admit, cat = [], MagicMock(), port.ResolvedMCPCatalog
    mcp.on_auth_required = sigs.append
    rc = lambda r, s, f=False: mcp.reconfigure(
        mcp._catalog, force_remote_discovery=f, port_catalog=cat(r, s)
    )
    ak = {"server_name": "web", "remote_name": "a", "arguments": {}}
    ca = lambda: mcp.call_server_tool(**ak, admit=admit)
    ac = lambda r: mcp.authorization_changed(name="web", descriptor_revision=r)
    await mcp.read()
    assert await _fail_code(ca()) == "mcp_unknown_tool"
    await mcp.discover_pending()
    assert len(sigs) == len(auth.resolve_calls) == 1 and not mcp.discovery_due
    assert "web" not in mcp.sources() and not methods and admit.call_count == 0
    assert await _fail_code(ca()) == "mcp_authorization_required"
    assert (await rc("r2", (srv,))).sources[0].status == "needs_auth"
    assert len(sigs) == len(auth.resolve_calls) == 1
    auth.resolves = [http_t.AuthSnap({}, "c2", "r-other")]
    assert await _fail_code(ac("d2")) == "mcp_stale_authorization"
    a2 = replace(srv.authorization, descriptor_revision="d2")
    auth.resolves = [http_t.AuthSnap({}, "c1", "d2")]
    st = (await rc("r3", (replace(srv, authorization=a2),), True)).sources[0]
    assert st.status == "connected" and "tools/list" in methods
    await rc("r4", ())
    for coro in (ac("d3"), mcp.suspend(name="web", tool_name="a")):
        assert await _fail_code(coro) == "mcp_unknown_server"


async def test_http_admit_read_resource_recovery_and_suspend(tmp_path, monkeypatch):
    auth, src = http_t._FakeAuth(), http_t._src("web")
    c1, c2 = [{"uri": "ui://m", "text": "hi"}], [{"uri": "ui://p", "text": "ok"}]
    rm = {"ui://m": {"contents": c1, "_meta": {"r": 2}}, "ui://p": {"contents": c2}}
    s0 = http_t._srv("web", "none")
    mcp, m, _ = _http_mcp(tmp_path, s0, tools=("a", "b"), resources=rm, auth=auth)
    await mcp.discover_pending()
    deny, seen, noop = MagicMock(side_effect=PermissionError("no")), [], lambda _s: None
    ak = {"server_name": "web", "remote_name": "a", "arguments": {}}
    call = lambda a: mcp.call_server_tool(**ak, admit=a)
    read = lambda u, a=noop: mcp.read_resource(server_name="web", uri=u, admit=a)
    achg = lambda r: mcp.authorization_changed(name="web", descriptor_revision=r)
    for coro in (call(deny), read("ui://m", deny)):
        with pytest.raises(PermissionError, match="no"):
            await coro
    assert m.count("tools/call") == m.count("resources/read") == 0
    res = await call(lambda s, t: seen.append((s.name, t.remote_name)))
    assert seen == [("web", "a")]
    assert res.content == ({"type": "text", "text": "echo:a"},)
    assert await read("ui://m", lambda s: seen.append(s.name)) == rm["ui://m"]
    assert seen[-1] == "web"
    plain = await read("ui://p")
    assert plain == rm["ui://p"] and "_meta" not in plain
    n_reads = m.count("resources/read")
    for bad in ("", "   "):
        assert await _fail_code(read(bad)) == "mcp_call_failed"
    assert m.count("resources/read") == n_reads and mcp._http_host is not None
    for exc, code in (
        (McpOAuthRequiredError("x"), "mcp_authorization_required"),
        (McpSourceUnavailableError("x"), "mcp_call_failed"),
    ):
        monkeypatch.setattr(mcp._http_host, "read_resource", AsyncMock(side_effect=exc))
        assert await _fail_code(read("ui://m")) == code
    auth.resolves = [http_t.AuthReq("missing", "r2", "c1")]
    assert (await achg("r2")).sources[0].status == "needs_auth"
    skip = MagicMock()
    assert await _fail_code(read("ui://m", skip)) == "mcp_authorization_required"
    assert skip.call_count == 0
    auth.resolves = [http_t.AuthSnap({}, "c2", "r3")]
    st = (await achg("r3")).sources[0]
    assert (st.status, st.descriptor_revision) == ("enabled", "r3")
    await mcp.suspend(name="web", tool_name="b")
    assert [t.name for t in (await mcp.list_tools(src)).tools] == ["a"]
    await mcp.suspend(name="web", tool_name=None)
    assert "web" not in mcp.sources() and (await mcp.list_tools(src)).tools == []


async def test_http_mcp_glob_hyphen_unlisted_and_collision_filtering(tmp_path):
    srv = http_t._srv("my-docs", "none", disabled_tools=frozenset({"off"}))
    en, dis = ("my_docs_*",), ("my_docs_del_*", "re:my_docs_sec_.*")
    ts = ("read-p", "del-p", "sec-k", "off")
    mcp, m, _ = _http_mcp(tmp_path / "hyp", srv, tools=ts, enabled=en, disabled=dis)
    src = http_t._src("my-docs")
    await mcp.discover_pending()
    assert [t.name for t in (await mcp.list_tools(src)).tools] == ["read-p"]
    # Listed match succeeds on model path; unlisted tool is refused on model path
    # while host-level _allowed_http_tools still evaluates it.
    assert mcp._http_host is not None
    res = await mcp.call_tool(_call_request(src, tool="read-p"))
    assert isinstance(res, McpToolCallSucceeded)
    with pytest.raises(McpSourceUnavailableError, match="has no tool"):
        await mcp.call_tool(_call_request(src, tool="new-ok"))
    host_res = await mcp._http_host.call_tool(_call_request(src, tool="new-ok"))
    assert isinstance(host_res, McpToolCallSucceeded)
    n_calls = m.count("tools/call")
    for blocked in ("del-p", "sec-k", "off", "del-unlisted"):
        with pytest.raises(McpSourceUnavailableError):
            await mcp.call_tool(_call_request(src, tool=blocked))
        with pytest.raises(McpSourceUnavailableError):
            await mcp._http_host.call_tool(_call_request(src, tool=blocked))
    assert m.count("tools/call") == n_calls

    # Cross-server ("m-a"/"g" vs "m_a"/"g") and intra-server ("d"/"a-b" vs "a_b")
    dig = lambda b: hashlib.sha256(b).hexdigest()[:8]
    en2 = (f"m_a_g_{dig(b'm-a\0g')}", f"d_a_b_{dig(b'd\0a-b')}")
    srvs = tuple(http_t._srv(n, "none") for n in ("m-a", "m_a", "d"))
    mcp2, _, _ = _http_mcp(
        tmp_path / "col", *srvs, tools=("g", "a-b", "a_b"), enabled=en2
    )
    await mcp2.discover_pending()
    for n, want in (("m-a", ["g"]), ("m_a", []), ("d", ["a-b"])):
        assert [t.name for t in (await mcp2.list_tools(http_t._src(n))).tools] == want
    for n, tool in (("m-a", "g"), ("d", "a-b")):
        res = await mcp2.call_tool(_call_request(http_t._src(n), tool=tool))
        assert isinstance(res, McpToolCallSucceeded)
    for n, tool in (("m_a", "g"), ("d", "a_b")):
        with pytest.raises(McpSourceUnavailableError):
            await mcp2.call_tool(_call_request(http_t._src(n), tool=tool))


async def test_http_mcp_unlisted_collision_disambiguation(tmp_path):
    dig = lambda b: hashlib.sha256(b).hexdigest()[:8]
    # Unlisted sibling "a_b" colliding with listed "a-b" on the same HTTP server.
    d_srv = http_t._srv("d", "none")
    d_dis = f"d_a_b_{dig(b'd\0a_b')}"
    mcp_deny, m_deny, _ = _http_mcp(
        tmp_path / "sib-deny", d_srv, tools=("a-b",), disabled=(d_dis,)
    )
    await mcp_deny.discover_pending()
    assert mcp_deny._http_host is not None
    with pytest.raises(McpSourceUnavailableError):
        await mcp_deny._http_host.call_tool(_call_request(http_t._src("d"), tool="a_b"))
    assert m_deny.count("tools/call") == 0

    mcp_plain, m_plain, _ = _http_mcp(
        tmp_path / "sib-plain", d_srv, tools=("a-b",), enabled=("d_a_b",)
    )
    await mcp_plain.discover_pending()
    assert mcp_plain._http_host is not None
    with pytest.raises(McpSourceUnavailableError):
        await mcp_plain._http_host.call_tool(
            _call_request(http_t._src("d"), tool="a_b")
        )
    assert m_plain.count("tools/call") == 0

    mcp_allow, _, _ = _http_mcp(
        tmp_path / "sib-allow", d_srv, tools=("a-b",), enabled=(d_dis,)
    )
    await mcp_allow.discover_pending()
    assert mcp_allow._http_host is not None
    with pytest.raises(McpSourceUnavailableError, match="has no tool"):
        await mcp_allow.call_tool(_call_request(http_t._src("d"), tool="a_b"))
    res = await mcp_allow._http_host.call_tool(
        _call_request(http_t._src("d"), tool="a_b")
    )
    assert isinstance(res, McpToolCallSucceeded)

    # Unlisted HTTP call before discover_pending colliding with another discovered HTTP server.
    m_dash, m_under = http_t._srv("m-a", "none"), http_t._srv("m_a", "none")
    cross_dis = f"m_a_g_{dig(b'm_a\0g')}"
    mcp_x_deny, m_x_deny, _ = _http_mcp(
        tmp_path / "x-deny", m_dash, m_under, tools=("g",), disabled=(cross_dis,)
    )
    await mcp_x_deny.list_tools(http_t._src("m-a"))
    assert mcp_x_deny._http_host is not None
    with pytest.raises(McpSourceUnavailableError):
        await mcp_x_deny._http_host.call_tool(
            _call_request(http_t._src("m_a"), tool="g")
        )
    assert m_x_deny.count("tools/call") == 0

    mcp_x_allow, _, _ = _http_mcp(
        tmp_path / "x-allow", m_dash, m_under, tools=("g",), enabled=(cross_dis,)
    )
    await mcp_x_allow.list_tools(http_t._src("m-a"))
    assert mcp_x_allow._http_host is not None
    with pytest.raises(McpSourceUnavailableError, match="has no tool"):
        await mcp_x_allow.call_tool(_call_request(http_t._src("m_a"), tool="g"))
    res2 = await mcp_x_allow._http_host.call_tool(
        _call_request(http_t._src("m_a"), tool="g")
    )
    assert isinstance(res2, McpToolCallSucceeded)

    # Unlisted HTTP call colliding with a discovered stdio server.
    stdio_args = (fake_mcp_app_server.__file__, str(tmp_path / "stdio-col.jsonl"))
    st_srv = replace(
        http_t._srv("m-a", "none", transport="stdio", url=None),
        command=sys.executable,
        args=stdio_args,
    )
    stdio_dis = f"m_a_show_{dig(b'm_a\0show')}"
    mcp_st, m_st, _ = _http_mcp(
        tmp_path / "st-col", st_srv, m_under, tools=("other",), disabled=(stdio_dis,)
    )
    try:
        await mcp_st.discover_pending()
        assert mcp_st._http_host is not None
        with pytest.raises(McpSourceUnavailableError):
            await mcp_st._http_host.call_tool(
                _call_request(http_t._src("m_a"), tool="show")
            )
        assert m_st.count("tools/call") == 0
    finally:
        await mcp_st.aclose()


async def test_http_authorization_changed_releases_lock_across_resolve_and_fetch(
    tmp_path, monkeypatch
):
    resolve_entered, release_resolve = asyncio.Event(), asyncio.Event()
    fetch_entered, release_fetch = asyncio.Event(), asyncio.Event()

    class _BlockingAuth(http_t._FakeAuth):
        async def resolve(self, reference):
            if (
                reference.server_name == "auth-srv"
                and reference.descriptor_revision == "d2"
            ):
                resolve_entered.set()
                await release_resolve.wait()
            return await super().resolve(reference)

    auth = _BlockingAuth()
    s1 = http_t._srv("auth-srv", "oauth", url="https://auth.example.test/v1")
    other_url = "https://other.example.test/v1"
    s2 = http_t._srv("other", "none", url=other_url)
    mcp, _, _ = _http_mcp(tmp_path, s1, s2, tools=("ping",), auth=auth)
    await mcp.discover_pending()
    assert mcp._http_host is not None
    orig_list = mcp._http_host.list_unfiltered_tools

    async def _gated_list(source):
        if source.id == "auth-srv":
            fetch_entered.set()
            await release_fetch.wait()
        return await orig_list(source)

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _gated_list)
    other_req = _call_request(http_t._src("other", other_url), tool="ping")
    task = asyncio.create_task(
        mcp.authorization_changed(name="auth-srv", descriptor_revision="d2")
    )
    try:
        await asyncio.wait_for(resolve_entered.wait(), timeout=2.0)
        await asyncio.wait_for(mcp._discover(), timeout=2.0)
        res1 = await asyncio.wait_for(mcp.call_tool(other_req), timeout=2.0)
        assert isinstance(res1, McpToolCallSucceeded)
        release_resolve.set()
        await asyncio.wait_for(fetch_entered.wait(), timeout=2.0)
        await asyncio.wait_for(mcp._discover(), timeout=2.0)
        res2 = await asyncio.wait_for(mcp.call_tool(other_req), timeout=2.0)
        assert isinstance(res2, McpToolCallSucceeded)
        release_fetch.set()
        snap = await asyncio.wait_for(task, timeout=2.0)
        by_name = {s.name: s for s in snap.sources}
        assert by_name["auth-srv"].descriptor_revision == "d2"
        assert by_name["auth-srv"].status == "connected"
    finally:
        release_resolve.set()
        release_fetch.set()
        await asyncio.gather(task, return_exceptions=True)
        await mcp.aclose()


async def test_http_stale_fetch_ignored_and_concurrent_fetches_coalesce(
    tmp_path, monkeypatch
):
    srv = http_t._srv("web", "none")
    src = http_t._src("web")
    mcp, _, _ = _http_mcp(tmp_path, srv, tools=("echo",))
    await mcp.read()
    assert mcp._http_host is not None

    # 1) Two concurrent fetches for the same (server, key, gen) coalesce to 1 call.
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def _coalesced_list(_source):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return http_t._cat("alpha")

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _coalesced_list)
    t1 = asyncio.create_task(mcp.discover_pending())
    t2 = asyncio.create_task(mcp.list_tools(src))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    await asyncio.sleep(0)
    release.set()
    snap, cat = await asyncio.gather(t1, t2)
    assert calls == 1
    assert [d.remote_name for d in snap.sources[0].descriptors] == ["alpha"]
    assert [t.name for t in cat.tools] == ["alpha"]

    # 2) Stale discover_pending fetch superseded by reconfigure does not overwrite state.
    stale_entered, release_stale = asyncio.Event(), asyncio.Event()
    phase = 0

    async def _raced_list(_source):
        nonlocal phase
        phase += 1
        if phase == 1:
            stale_entered.set()
            await release_stale.wait()
            return http_t._cat("stale-tool")
        return http_t._cat("fresh-tool")

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _raced_list)
    mcp._http_states["web"] = replace(mcp._http_states["web"], refresh_due=True)
    stale_task = asyncio.create_task(mcp.discover_pending(refresh=True))
    try:
        await asyncio.wait_for(stale_entered.wait(), timeout=2.0)
        reconf = await mcp.reconfigure(
            mcp._catalog,
            force_remote_discovery=True,
            port_catalog=port.ResolvedMCPCatalog("rev-2", (srv,)),
        )
        assert [d.remote_name for d in reconf.sources[0].descriptors] == ["fresh-tool"]
        release_stale.set()
        await asyncio.wait_for(stale_task, timeout=2.0)
        final_descs = [
            d.remote_name for d in mcp._http_states["web"].source.descriptors
        ]
        assert final_descs == ["fresh-tool"]
    finally:
        release_stale.set()
        await asyncio.gather(stale_task, return_exceptions=True)
        await mcp.aclose()


async def test_http_call_tool_refuses_app_only_non_object_and_unlisted(tmp_path):
    tools = (
        {"name": "ok-tool", "inputSchema": {"type": "object"}},
        {
            "name": "app-only",
            "inputSchema": {"type": "object"},
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {"name": "bad-schema", "inputSchema": {"type": "string"}},
    )
    srv = http_t._srv("web", "none")
    src = http_t._src("web")
    mcp, methods, _ = _http_mcp(tmp_path, srv, tools=tools)
    try:
        await mcp.discover_pending()
        res = await mcp.call_tool(_call_request(src, tool="ok-tool"))
        assert isinstance(res, McpToolCallSucceeded)
        calls_before = methods.count("tools/call")
        for blocked in ("app-only", "bad-schema", "unlisted"):
            with pytest.raises(McpSourceUnavailableError, match="has no tool"):
                await mcp.call_tool(_call_request(src, tool=blocked))
        assert methods.count("tools/call") == calls_before
        app_res = await mcp.call_server_tool(
            server_name="web",
            remote_name="app-only",
            arguments={},
            admit=lambda _s, _t: None,
        )
        assert not app_res.is_error
        assert app_res.content == ({"type": "text", "text": "echo:app-only"},)
        assert methods.count("tools/call") == calls_before + 1
    finally:
        await mcp.aclose()


async def test_http_unrelated_suspend_and_auth_change_preserve_inflight_fetch(
    tmp_path, monkeypatch
):
    url_a = "https://srv-a.example.test/v1"
    url_b = "https://srv-b.example.test/v1"
    srv_a = http_t._srv("srv-a", "none", url=url_a)
    srv_b = http_t._srv("srv-b", "oauth", url=url_b)
    src_a = http_t._src("srv-a", url_a)
    auth = http_t._FakeAuth()
    mcp, _, _ = _http_mcp(tmp_path, srv_a, srv_b, tools=("ping",), auth=auth)
    await mcp.read()
    assert mcp._http_host is not None
    orig_list = mcp._http_host.list_unfiltered_tools

    # 1) suspend(srv-b) during in-flight list_tools(srv-a) preserves srv-a state & callability.
    entered, release = asyncio.Event(), asyncio.Event()

    async def _gated_list(source):
        if source.id == "srv-a":
            entered.set()
            await release.wait()
        return await orig_list(source)

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _gated_list)
    fetch_a = asyncio.create_task(mcp.list_tools(src_a))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        await mcp.suspend(name="srv-b", tool_name=None)
        release.set()
        cat = await asyncio.wait_for(fetch_a, timeout=2.0)
        assert [t.name for t in cat.tools] == ["ping"]
        assert [
            d.remote_name for d in mcp._http_states["srv-a"].source.descriptors
        ] == ["ping"]
        res = await mcp.call_tool(_call_request(src_a, tool="ping"))
        assert isinstance(res, McpToolCallSucceeded)

        # 2) authorization_changed(srv-b) during in-flight discover_pending(srv-a) preserves srv-a.
        await mcp.reconfigure(
            mcp._catalog,
            force_remote_discovery=False,
            cached_only=True,
            port_catalog=port.ResolvedMCPCatalog("rev-2", (srv_a, srv_b)),
        )
        entered.clear()
        release.clear()
        mcp._http_states["srv-a"] = replace(mcp._http_states["srv-a"], refresh_due=True)
        mcp._http_states["srv-b"] = replace(
            mcp._http_states["srv-b"], refresh_due=False
        )
        auth.resolves = [http_t.AuthSnap({}, "c2", "d2")]
        disc = asyncio.create_task(mcp.discover_pending(refresh=True))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        await mcp.authorization_changed(name="srv-b", descriptor_revision="d2")
        release.set()
        await asyncio.wait_for(disc, timeout=2.0)
        assert [
            d.remote_name for d in mcp._http_states["srv-a"].source.descriptors
        ] == ["ping"]
        res2 = await mcp.call_tool(_call_request(src_a, tool="ping"))
        assert isinstance(res2, McpToolCallSucceeded)
    finally:
        release.set()
        await asyncio.gather(fetch_a, return_exceptions=True)
        await mcp.aclose()


async def test_http_concurrent_read_and_list_during_initial_reconfigure(
    tmp_path, monkeypatch
):
    init_url = "https://init.example.test/v1"
    new_url = "https://new.example.test/v1"
    srv_init = http_t._srv("web", "none", url=init_url)
    srv_new = http_t._srv("web", "none", url=new_url)
    mcp, _, _ = _http_mcp(tmp_path, srv_init, tools=("forced-tool",))
    assert not mcp._configured
    assert mcp._http_host is not None

    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def _gated_list(source):
        nonlocal calls
        calls += 1
        assert source.url == new_url
        entered.set()
        await release.wait()
        return http_t._cat("forced-tool")

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _gated_list)
    new_catalog = replace(
        mcp._catalog,
        revision="rev-2",
        servers=(replace(mcp._catalog.servers[0], url=new_url),),
    )
    reconf_task = asyncio.create_task(
        mcp.reconfigure(
            new_catalog,
            force_remote_discovery=True,
            cached_only=False,
            port_catalog=port.ResolvedMCPCatalog("rev-2", (srv_new,)),
        )
    )
    list_task: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        snap_mid = await asyncio.wait_for(mcp.read(), timeout=2.0)
        assert snap_mid.catalog_revision == "rev-2"
        assert mcp._configured
        assert mcp._initial_port_catalog is None
        assert mcp._http_servers["web"].url == new_url
        list_task = asyncio.create_task(mcp.list_tools(http_t._src("web", new_url)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        release.set()
        snap_end = await asyncio.wait_for(reconf_task, timeout=2.0)
        listed = await asyncio.wait_for(list_task, timeout=2.0)
        assert calls == 1
        assert mcp._http_servers["web"].url == new_url
        assert [d.remote_name for d in snap_end.sources[0].descriptors] == [
            "forced-tool"
        ]
        assert [t.name for t in listed.tools] == ["forced-tool"]
    finally:
        release.set()
        tasks = [reconf_task, *([list_task] if list_task is not None else [])]
        await asyncio.gather(*tasks, return_exceptions=True)
        await mcp.aclose()


@pytest.mark.parametrize("mode", ["suspend", "reconfigure"])
async def test_http_authorization_changed_bails_when_mutated_during_resolve(
    tmp_path, monkeypatch, mode
):
    entered, release = asyncio.Event(), asyncio.Event()

    class _GatedAuth(http_t._FakeAuth):
        async def resolve(self, reference):
            if reference.descriptor_revision == "d2":
                entered.set()
                await release.wait()
            return await super().resolve(reference)

    auth = _GatedAuth()
    srv = http_t._srv("auth-srv", "oauth", url="https://auth.example.test/v1")
    mcp, _, _ = _http_mcp(tmp_path / mode, srv, tools=("ping",), auth=auth)
    await mcp.read()
    assert mcp._http_host is not None
    list_calls = 0

    async def _count_list(_source):
        nonlocal list_calls
        list_calls += 1
        return http_t._cat("ping")

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _count_list)
    task = asyncio.create_task(
        mcp.authorization_changed(name="auth-srv", descriptor_revision="d2")
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        if mode == "suspend":
            await mcp.suspend(name="auth-srv", tool_name=None)
        else:
            updated_srv = replace(
                srv,
                url="https://auth-v2.example.test/v1",
                authorization=replace(srv.authorization, descriptor_revision="d3"),
            )
            await mcp.reconfigure(
                mcp._catalog,
                force_remote_discovery=False,
                cached_only=True,
                port_catalog=port.ResolvedMCPCatalog("rev-2", (updated_srv,)),
            )
        release.set()
        snap = await asyncio.wait_for(task, timeout=2.0)
        assert list_calls == 0
        if mode == "suspend":
            assert snap.sources[0].status == "disabled"
            assert mcp._http_servers["auth-srv"].disabled
        else:
            assert (
                mcp._http_servers["auth-srv"].url == "https://auth-v2.example.test/v1"
            )
            assert (
                mcp._http_servers["auth-srv"].authorization.descriptor_revision == "d3"
            )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await mcp.aclose()


async def test_http_coalesced_fetch_writes_cache_once_and_survives_waiter_cancel(
    tmp_path, monkeypatch
):
    srv = http_t._srv("web", "none")
    src = http_t._src("web")
    mcp, _, _ = _http_mcp(tmp_path, srv, tools=("alpha",))
    await mcp.read()
    assert mcp._http_host is not None
    cached = mcp._get_http_cache()
    assert cached is not None
    cache = cached[0]
    orig_write = cache.write

    list_calls = 0
    cache_writes = 0
    entered, release = asyncio.Event(), asyncio.Event()

    async def _gated_list(_source):
        nonlocal list_calls
        list_calls += 1
        entered.set()
        await release.wait()
        return http_t._cat("alpha")

    async def _counted_write(*args, **kwargs):
        nonlocal cache_writes
        cache_writes += 1
        return await orig_write(*args, **kwargs)

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _gated_list)
    monkeypatch.setattr(cache, "write", _counted_write)

    try:
        # 1) Two coalesced waiters trigger one tools/list and one cache.write.
        w1 = asyncio.create_task(mcp.list_tools(src))
        w2 = asyncio.create_task(mcp.discover_pending())
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        release.set()
        cat1, snap1 = await asyncio.gather(w1, w2)
        assert [t.name for t in cat1.tools] == ["alpha"]
        assert [d.remote_name for d in snap1.sources[0].descriptors] == ["alpha"]
        assert list_calls == 1
        assert cache_writes == 1

        # 2) Cancelling the first waiter does not break a peer waiter on the same flight.
        entered.clear()
        release.clear()
        mcp._http_states["web"] = replace(mcp._http_states["web"], refresh_due=True)
        c1 = asyncio.create_task(mcp.list_tools(src))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        c2 = asyncio.create_task(mcp.discover_pending(refresh=True))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        c1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await c1
        release.set()
        snap2 = await asyncio.wait_for(c2, timeout=2.0)
        assert [d.remote_name for d in snap2.sources[0].descriptors] == ["alpha"]
        assert list_calls == 2
        assert cache_writes == 2
    finally:
        release.set()
        await mcp.aclose()


async def test_target_session_mcp_does_not_retain_session_context(
    tmp_path: Path,
) -> None:
    class _WeakContext(SimpleNamespace):
        pass

    auth = http_t._FakeAuth()
    srv = http_t._srv("web", "none")
    pool = cast(Any, http_t._Pool(http_t._wire(rec={"methods": []}, tools=("echo",))))
    cfg = SimpleNamespace(
        enable_mcp=False, enabled_tools=(), disabled_tools=(), mcp_servers=()
    )
    context: Any = _WeakContext(
        mcp_authorization_provider=auth,
        mcp_principal_scope="scope-1",
        mcp_catalog=port.ResolvedMCPCatalog("rev-1", (srv,)),
        config_orchestrator=SimpleNamespace(config=cfg),
        mcp_stdio_pool=None,
        mcp_cache_root=str(tmp_path / "cache"),
        mcp_enable_system_trust_store=False,
        mcp_client_certificate=None,
        mcp_user_agent="vibe-test",
        mcp_client_info=None,
        http_transport_pool=None,
        mcp_discovery_flights=None,
        provided_names=ProvidedToolNames(),
        environment=None,
        workspace=None,
    )
    ref = weakref.ref(context)

    mcp = TargetSessionMCP(context, "s-weakref", http_transport_pool=pool)
    del context
    gc.collect()
    assert ref() is None

    try:
        snap = await mcp.discover_pending()
        assert snap.sources[0].status == "enabled"
        auth.resolves = [http_t.AuthSnap({}, "c2", "r2")]
        updated = await mcp.authorization_changed(name="web", descriptor_revision="r2")
        assert updated.sources[0].descriptor_revision == "r2"
    finally:
        await mcp.aclose()


async def test_http_authorization_changed_serializes_and_preserves_non_conflicting_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d2_entered, d2_release = asyncio.Event(), asyncio.Event()
    d3_entered, d3_release = asyncio.Event(), asyncio.Event()
    d2_fetch_entered, d2_fetch_release = asyncio.Event(), asyncio.Event()
    d4_entered, d4_release = asyncio.Event(), asyncio.Event()
    d5_entered, d5_release = asyncio.Event(), asyncio.Event()
    resolve_order: list[str] = []

    class _OrderedAuth(http_t._FakeAuth):
        async def resolve(self, reference: port.MCPAuthorizationRef):
            rev = reference.descriptor_revision
            resolve_order.append(rev)
            if rev == "d2":
                d2_entered.set()
                await d2_release.wait()
            elif rev == "d3":
                d3_entered.set()
                await d3_release.wait()
            elif rev == "d4":
                d4_entered.set()
                await d4_release.wait()
            elif rev == "d5":
                d5_entered.set()
                await d5_release.wait()
            return http_t.AuthSnap({}, f"c-{rev}", rev)

    srv = http_t._srv("auth-srv", "oauth", url="https://auth.example.test/v1")
    src = http_t._src("auth-srv", "https://auth.example.test/v1")
    mcp, _, _ = _http_mcp(tmp_path, srv, tools=("a", "b"), auth=_OrderedAuth())
    await mcp.read()
    assert mcp._http_host is not None
    fetch_calls = 0

    async def _gated_list(_source: Any):
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            d2_fetch_entered.set()
            await d2_fetch_release.wait()
            return http_t._cat("from-d2")
        return http_t._cat("a", "b")

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _gated_list)
    t_d2 = asyncio.create_task(
        mcp.authorization_changed(name="auth-srv", descriptor_revision="d2")
    )
    t_d3: asyncio.Task[Any] | None = None
    t_d4: asyncio.Task[Any] | None = None
    t_d5: asyncio.Task[Any] | None = None
    try:
        # 1) Overlapping d2 + d3: d3 waits during d2's resolve, then runs without
        # being blocked by d2's slow tools/list and is never discarded by d2.
        await asyncio.wait_for(d2_entered.wait(), timeout=2.0)
        t_d3 = asyncio.create_task(
            mcp.authorization_changed(name="auth-srv", descriptor_revision="d3")
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert resolve_order == ["d2"]
        d2_release.set()
        await asyncio.wait_for(d2_fetch_entered.wait(), timeout=2.0)
        await asyncio.wait_for(d3_entered.wait(), timeout=2.0)
        d3_release.set()
        snap_d3 = await asyncio.wait_for(t_d3, timeout=2.0)
        assert resolve_order == ["d2", "d3"]
        assert not t_d2.done()
        assert snap_d3.sources[0].descriptor_revision == "d3"
        d2_fetch_release.set()
        await asyncio.wait_for(t_d2, timeout=2.0)
        assert mcp._http_servers["auth-srv"].authorization.descriptor_revision == "d3"
        assert [
            d.remote_name for d in mcp._http_states["auth-srv"].source.descriptors
        ] == ["a", "b"]

        # 2) Concurrent single-tool suspend during resolve preserves both updates.
        t_d4 = asyncio.create_task(
            mcp.authorization_changed(name="auth-srv", descriptor_revision="d4")
        )
        await asyncio.wait_for(d4_entered.wait(), timeout=2.0)
        await mcp.suspend(name="auth-srv", tool_name="b")
        d4_release.set()
        snap_d4 = await asyncio.wait_for(t_d4, timeout=2.0)
        assert snap_d4.sources[0].descriptor_revision == "d4"
        assert mcp._http_servers["auth-srv"].disabled_tools == frozenset({"b"})
        assert [t.name for t in (await mcp.list_tools(src)).tools] == ["a"]

        # 3) Concurrent prompt edit during resolve preserves both updates.
        t_d5 = asyncio.create_task(
            mcp.authorization_changed(name="auth-srv", descriptor_revision="d5")
        )
        await asyncio.wait_for(d5_entered.wait(), timeout=2.0)
        edited = replace(mcp._http_servers["auth-srv"], prompt="updated prompt")
        await mcp.reconfigure(
            mcp._catalog,
            force_remote_discovery=False,
            cached_only=True,
            port_catalog=port.ResolvedMCPCatalog("rev-prompt", (edited,)),
        )
        d5_release.set()
        snap_d5 = await asyncio.wait_for(t_d5, timeout=2.0)
        assert snap_d5.sources[0].descriptor_revision == "d5"
        assert mcp._http_servers["auth-srv"].prompt == "updated prompt"
    finally:
        for ev in (d2_release, d3_release, d2_fetch_release, d4_release, d5_release):
            ev.set()
        pending = [t for t in (t_d2, t_d3, t_d4, t_d5) if t is not None]
        await asyncio.gather(*pending, return_exceptions=True)
        await mcp.aclose()


@pytest.mark.parametrize("mode", ["suspend", "remove"])
@pytest.mark.parametrize("outcome", ["error", "stale_revision"])
async def test_http_authorization_changed_superseded_resolve_returns_snapshot(
    tmp_path: Path, mode: str, outcome: str
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    class _FailOrStaleAuth(http_t._FakeAuth):
        async def resolve(self, reference: port.MCPAuthorizationRef):
            if reference.descriptor_revision == "d2":
                entered.set()
                await release.wait()
                if outcome == "error":
                    raise RuntimeError("resolve boom")
                return http_t.AuthSnap({}, "c2", "wrong-rev")
            return await super().resolve(reference)

    srv = http_t._srv("auth-srv", "oauth", url="https://auth.example.test/v1")
    mcp, _, _ = _http_mcp(
        tmp_path / f"{mode}-{outcome}", srv, tools=("ping",), auth=_FailOrStaleAuth()
    )
    await mcp.read()
    task = asyncio.create_task(
        mcp.authorization_changed(name="auth-srv", descriptor_revision="d2")
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        if mode == "suspend":
            await mcp.suspend(name="auth-srv", tool_name=None)
        else:
            await mcp.reconfigure(
                mcp._catalog,
                force_remote_discovery=False,
                cached_only=True,
                port_catalog=port.ResolvedMCPCatalog("rev-removed", ()),
            )
        release.set()
        snap = await asyncio.wait_for(task, timeout=2.0)
        if mode == "suspend":
            assert snap.sources[0].status == "disabled"
        else:
            assert snap.sources == ()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await mcp.aclose()


async def test_http_authorization_changed_unsuperseded_resolve_error_propagates(
    tmp_path: Path,
) -> None:
    class _ErrorAuth(http_t._FakeAuth):
        async def resolve(self, reference: port.MCPAuthorizationRef):
            raise RuntimeError("resolve boom")

    srv = http_t._srv("auth-srv", "oauth", url="https://auth.example.test/v1")
    mcp, _, _ = _http_mcp(tmp_path, srv, tools=("ping",), auth=_ErrorAuth())
    await mcp.read()
    try:
        with pytest.raises(RuntimeError, match="resolve boom"):
            await mcp.authorization_changed(name="auth-srv", descriptor_revision="d2")
    finally:
        await mcp.aclose()


async def test_http_stale_fetch_cannot_overwrite_disk_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = http_t._srv("web", "none")
    mcp, _, _ = _http_mcp(tmp_path, srv, tools=("init",))
    await mcp.read()
    assert mcp._http_host is not None
    cached = mcp._get_http_cache()
    assert cached is not None
    cache = cached[0]
    orig_write = cache.write

    written: list[list[str]] = []
    phase = 0

    async def _list_by_phase(_source: Any):
        nonlocal phase
        phase += 1
        return http_t._cat({1: "stale", 2: "fresh", 3: "older", 4: "newer"}[phase])

    write3_entered, write3_release = asyncio.Event(), asyncio.Event()

    async def _tracked_write(key: Any, *, source_name: str, descriptors: Any, now: Any):
        names = [d.remote_name for d in descriptors]
        if names == ["older"]:
            write3_entered.set()
            await write3_release.wait()
        written.append(names)
        return await orig_write(
            key, source_name=source_name, descriptors=descriptors, now=now
        )

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _list_by_phase)
    monkeypatch.setattr(cache, "write", _tracked_write)

    f1: asyncio.Task[Any] | None = None
    f2: asyncio.Task[Any] | None = None
    f3: asyncio.Task[Any] | None = None
    f4: asyncio.Task[Any] | None = None
    try:
        # 1) Stale flight parked behind _http_cache_lock skips disk write after newer gen.
        async with mcp._http_cache_lock:
            f1 = asyncio.create_task(mcp.discover_pending())
            while [
                d.remote_name for d in mcp._http_states["web"].source.descriptors
            ] != ["stale"]:
                await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not f1.done()
            f2 = asyncio.create_task(
                mcp.reconfigure(
                    mcp._catalog,
                    force_remote_discovery=True,
                    port_catalog=port.ResolvedMCPCatalog("rev-2", (srv,)),
                )
            )
            while [
                d.remote_name for d in mcp._http_states["web"].source.descriptors
            ] != ["fresh"]:
                await asyncio.sleep(0)
            await asyncio.sleep(0)
        await asyncio.wait_for(asyncio.gather(f1, f2), timeout=2.0)
        assert written == [["fresh"]]
        rec = await cache.read(
            _http_cache_key(srv), source_name="web", now=datetime.now(UTC)
        )
        assert rec is not None
        assert [d.remote_name for d in rec.descriptors] == ["fresh"]

        # 2) Newer flight waits for an in-progress older disk write and overwrites it.
        mcp._http_states["web"] = replace(mcp._http_states["web"], refresh_due=True)
        f3 = asyncio.create_task(mcp.discover_pending(refresh=True))
        await asyncio.wait_for(write3_entered.wait(), timeout=2.0)
        f4 = asyncio.create_task(
            mcp.reconfigure(
                mcp._catalog,
                force_remote_discovery=True,
                port_catalog=port.ResolvedMCPCatalog("rev-3", (srv,)),
            )
        )
        while [d.remote_name for d in mcp._http_states["web"].source.descriptors] != [
            "newer"
        ]:
            await asyncio.sleep(0)
        write3_release.set()
        await asyncio.wait_for(asyncio.gather(f3, f4), timeout=2.0)
        assert written[-2:] == [["older"], ["newer"]]
        rec2 = await cache.read(
            _http_cache_key(srv), source_name="web", now=datetime.now(UTC)
        )
        assert rec2 is not None
        assert [d.remote_name for d in rec2.descriptors] == ["newer"]
    finally:
        write3_release.set()
        pending = [t for t in (f1, f2, f3, f4) if t is not None]
        await asyncio.gather(*pending, return_exceptions=True)
        await mcp.aclose()


async def test_http_bookkeeping_dicts_pruned_and_readded_generation_monotonic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (a) Removing an HTTP server prunes _http_generations; removing + re-adding the
    # same server name while an earlier fetch is in flight assigns a higher generation
    # so the stale fetch cannot commit to state or disk cache.
    srv = http_t._srv("web", "none")
    mcp, _, _ = _http_mcp(tmp_path / "gen", srv, tools=("init",))
    await mcp.read()
    assert mcp._http_host is not None
    cached = mcp._get_http_cache()
    assert cached is not None
    cache = cached[0]
    gen1 = mcp._http_generations["web"]

    first_entered, first_release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def _list_tools(_source: Any):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_entered.set()
            await first_release.wait()
            return http_t._cat("stale")
        return http_t._cat("readded")

    monkeypatch.setattr(mcp._http_host, "list_unfiltered_tools", _list_tools)
    stale_task = asyncio.create_task(mcp.discover_pending())
    try:
        await asyncio.wait_for(first_entered.wait(), timeout=2.0)
        await mcp.reconfigure(
            ResolvedMCPCatalog(revision="rev-removed", servers=()),
            force_remote_discovery=False,
            cached_only=True,
            port_catalog=port.ResolvedMCPCatalog("rev-removed", ()),
        )
        assert mcp._http_generations == {}

        await mcp.reconfigure(
            mcp._catalog,
            force_remote_discovery=False,
            cached_only=False,
            port_catalog=port.ResolvedMCPCatalog("rev-readded", (srv,)),
        )
        assert mcp._http_generations["web"] > gen1
        assert [d.remote_name for d in mcp._http_states["web"].source.descriptors] == [
            "readded"
        ]

        first_release.set()
        await asyncio.wait_for(stale_task, timeout=2.0)
        assert [d.remote_name for d in mcp._http_states["web"].source.descriptors] == [
            "readded"
        ]
        rec = await cache.read(
            _http_cache_key(srv), source_name="web", now=datetime.now(UTC)
        )
        assert rec is not None
        assert [d.remote_name for d in rec.descriptors] == ["readded"]
    finally:
        first_release.set()
        await asyncio.gather(stale_task, return_exceptions=True)
        await mcp.aclose()

    # (b) _http_auth_locks is empty at rest after concurrent authorization_changed
    # calls (normal, queued cancel, active cancel, exception) and stdio/missing calls.
    d2_entered, d2_release = asyncio.Event(), asyncio.Event()
    hold_entered, hold_release = asyncio.Event(), asyncio.Event()

    class _LockPruneAuth(http_t._FakeAuth):
        async def resolve(self, reference: port.MCPAuthorizationRef):
            rev = reference.descriptor_revision
            if rev == "d2":
                d2_entered.set()
                await d2_release.wait()
            elif rev == "d-err":
                raise RuntimeError("resolve boom")
            elif rev == "d-hold":
                hold_entered.set()
                await hold_release.wait()
            return http_t.AuthSnap({}, f"c-{rev}", rev)

    auth_srv = http_t._srv("auth-srv", "oauth", url="https://auth.example.test/v1")
    auth_mcp, _, _ = _http_mcp(
        tmp_path / "locks", auth_srv, tools=("ping",), auth=_LockPruneAuth()
    )
    await auth_mcp.read()
    t_d2 = asyncio.create_task(
        auth_mcp.authorization_changed(name="auth-srv", descriptor_revision="d2")
    )
    t_cancel: asyncio.Task[Any] | None = None
    t_err: asyncio.Task[Any] | None = None
    t_ok: asyncio.Task[Any] | None = None
    t_hold: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(d2_entered.wait(), timeout=2.0)
        t_cancel = asyncio.create_task(
            auth_mcp.authorization_changed(
                name="auth-srv", descriptor_revision="d-cancel"
            )
        )
        t_err = asyncio.create_task(
            auth_mcp.authorization_changed(name="auth-srv", descriptor_revision="d-err")
        )
        t_ok = asyncio.create_task(
            auth_mcp.authorization_changed(name="auth-srv", descriptor_revision="d3")
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert auth_mcp._http_auth_locks["auth-srv"][1] == 4

        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel
        assert auth_mcp._http_auth_locks["auth-srv"][1] == 3

        d2_release.set()
        await asyncio.wait_for(t_d2, timeout=2.0)
        with pytest.raises(RuntimeError, match="resolve boom"):
            await asyncio.wait_for(t_err, timeout=2.0)
        snap = await asyncio.wait_for(t_ok, timeout=2.0)
        assert snap.sources[0].descriptor_revision == "d3"
        assert auth_mcp._http_auth_locks == {}

        t_hold = asyncio.create_task(
            auth_mcp.authorization_changed(
                name="auth-srv", descriptor_revision="d-hold"
            )
        )
        await asyncio.wait_for(hold_entered.wait(), timeout=2.0)
        t_hold.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_hold
        assert auth_mcp._http_auth_locks == {}

        with pytest.raises(MCPRuntimeFailure):
            await auth_mcp.authorization_changed(
                name="missing", descriptor_revision="x1"
            )
        assert auth_mcp._http_auth_locks == {}
    finally:
        d2_release.set()
        hold_release.set()
        pending = [t for t in (t_d2, t_cancel, t_err, t_ok, t_hold) if t is not None]
        await asyncio.gather(*pending, return_exceptions=True)
        await auth_mcp.aclose()

    stdio_mcp = _target_mcp(MCPSourceState(name="stdio-srv", status="connected"))
    cast(Any, stdio_mcp._runtime).authorization_changed = AsyncMock()
    await stdio_mcp.authorization_changed(name="stdio-srv", descriptor_revision="s2")
    assert cast(Any, stdio_mcp._runtime).authorization_changed.await_count == 1
    assert stdio_mcp._http_auth_locks == {}


async def test_legacy_host_http_sources_and_routing(tmp_path, monkeypatch):
    ctor = MagicMock(side_effect=AssertionError("MCPRuntime"))
    monkeypatch.setattr("vibe.app_server._target_mcp.MCPRuntime", ctor)
    srv = http_t._srv("web", "static", disabled_tools=frozenset({"off"}))
    mcp, methods, _ = _http_mcp(
        tmp_path, srv, auth=http_t._FakeAuth(), tools=("ok", "off")
    )
    pins = {"web": "mcp_web", "rem": "mcp_rem"}
    urls = {"rem": "https://rem.test/mcp"}
    mcp.restore_namespaces(
        saved_pins=pins,
        saved_mcps={},
        unreadable=False,
        http_urls=urls,
        legacy_host_servers=pins,
    )
    host_types = (agent_s.McpHostSourceConfiguration, api_m.McpHostSourceConfiguration)
    api_srcs = mcp.api_sources(retain=("rem",))
    for source in (mcp.sources()["web"], api_srcs["web"], api_srcs["rem"]):
        assert isinstance(source, host_types)
    host_src = _host_source("web")
    assert [tool.name for tool in (await mcp.list_tools(host_src)).tools] == ["ok"]
    result = await mcp.call_tool(_call_request(host_src, tool="ok"))
    assert isinstance(result, McpToolCallSucceeded)
    assert {"tools/list", "tools/call"} <= set(methods)
    await mcp.aclose()
    ctor.assert_not_called()


@pytest.mark.parametrize(("name", "ns"), [("web", "mcp_web"), ("a'b", "mcp_a_b")])
async def test_match_legacy_host_collision(tmp_path, name, ns):
    def collision(key: str, left: str, right: str) -> ToolNameCollisionError:
        msg = f"tool namespace {key!r} cannot hold tools of {left} and of {right}: x"
        return ToolNameCollisionError(msg)

    host_ref, http_ref = f"host source {name!r}", f"http source {http_t.URL!r}"
    other_ref = "http source 'https://other.test/mcp'"
    srv = http_t._srv(name, "none")
    guarded = _http_mcp(tmp_path, srv)[0]
    fallback = _http_mcp(tmp_path, srv, allow_legacy_host_fallback=True)[0]
    for inst in (guarded, fallback):
        inst.restore_namespaces(saved_pins={name: ns}, saved_mcps={}, unreadable=False)
    matching = collision(ns, host_ref, http_ref)
    assert guarded.match_legacy_host_collision(matching) is None
    assert fallback.match_legacy_host_collision(matching) == name
    for err in (
        ValueError(str(matching)),
        collision("mcp_x", host_ref, http_ref),
        collision(ns, host_ref, other_ref),
        collision(ns, http_ref, other_ref),
    ):
        assert fallback.match_legacy_host_collision(err) is None
    fallback.mark_legacy_host_server(name)
    assert fallback.match_legacy_host_collision(matching) is None
    await guarded.aclose()
    await fallback.aclose()
