from __future__ import annotations

import asyncio
from pathlib import Path
import sys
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
from vibe.app_server._target_mcp import TargetSessionMCP
from vibe.app_server._target_session_store import _RuntimeState, _SessionMCPHost
from vibe.app_server._unified_permissions import ProvidedToolNames
from vibe.app_server.protocol import McpAppServerSource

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


async def test_omitted_stdio_defaults_keep_target_fingerprint_stable_across_start_and_reload(
    tmp_path: Path,
) -> None:
    """Characterize target stdio defaults and MCP App fingerprints with a real child.

    Target Sessions refuse clients that send a ConnectionEnvironment, so
    ``context.environment`` and ``_mcp_stdio_defaults(context)`` are None.
    When a configured stdio server omits both ``cwd`` and ``env``, initial
    ``TargetSessionMCP.__init__`` and reload ``_harness_mcp_catalog`` must
    both start it in the session's folder, spawn the child cleanly, agree on
    ``mcp_app_fingerprint``, match ``McpAppSources.contacted_source`` (which
    reads the catalog as the session runs it), and rotate when ``args``
    change.
    """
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
        _as_session_starts,  # pyright: ignore[reportPrivateUsage]
        _harness_mcp_catalog,  # pyright: ignore[reportPrivateUsage]
        _mcp_session_folder,  # pyright: ignore[reportPrivateUsage]
        _mcp_stdio_defaults,  # pyright: ignore[reportPrivateUsage]
    )
    from vibe.core.tools.mcp.registry import MCPRegistry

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

    def _port_server(calls_file: Path, *, revision: str) -> PortResolvedMCPServerConfig:
        return PortResolvedMCPServerConfig(
            name="charts",
            transport="stdio",
            url=None,
            command=sys.executable,
            args=(fake_mcp_app_server.__file__, str(calls_file)),
            cwd=None,
            env={},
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
            environment=None,
            workspace=SimpleNamespace(workspace=SimpleNamespace(cwd=tmp_path)),
        ),
    )
    assert _mcp_stdio_defaults(context) is None

    empty_plugins = PluginMCPCatalog(MCPRegistry(), MCPAuthenticationService())
    folder = _mcp_session_folder(context)
    app_sources = McpAppSources(
        merged_catalog=lambda: _as_session_starts(current_port, None, folder),
        plugin_mcp=lambda: empty_plugins,
        plugin_provider=lambda: None,
        pinned_plugin_names=lambda: frozenset(),
        session_id="sess-stdio-char",
    )

    mcp = TargetSessionMCP(context, "sess-stdio-char")
    try:
        initial_contacted = mcp._catalog.servers[0]
        assert initial_contacted.cwd == tmp_path
        assert dict(initial_contacted.env) == {}

        reloaded_harness = _harness_mcp_catalog(
            initial_port,
            None,
            stdio=_mcp_stdio_defaults(context),
            session_folder=folder,
        )
        reloaded_contacted = reloaded_harness.servers[0]
        assert mcp_app_fingerprint(initial_contacted) == mcp_app_fingerprint(
            reloaded_contacted
        )

        # Spawn the real stdio child with omitted cwd/env and verify discovery.
        await mcp.reconfigure(reloaded_harness, force_remote_discovery=True)
        tools = await mcp.server_tools("charts")
        assert {t.remote_name for t in tools} >= {"show", "refresh"}

        expected = McpAppServerSource(
            server="charts",
            fingerprint=mcp_app_fingerprint(
                _as_session_starts(initial_port, None, folder).servers[0]
            ),
        )
        assert app_sources.source("charts") == expected
        assert app_sources.contacted_source(initial_contacted) == expected
        assert app_sources.contacted_source(reloaded_contacted) == expected

        # Changing args rotates the fingerprint and causes contacted_source to detect drift.
        current_port = PortResolvedMCPCatalog(
            revision="rev-2", servers=(_port_server(calls_v2, revision="rev-2"),)
        )
        rotated_harness = _harness_mcp_catalog(
            current_port,
            None,
            stdio=_mcp_stdio_defaults(context),
            session_folder=folder,
        )
        assert app_sources.contacted_source(reloaded_contacted) is None
        assert app_sources.contacted_source(rotated_harness.servers[0]) == (
            McpAppServerSource(
                server="charts",
                fingerprint=mcp_app_fingerprint(
                    _as_session_starts(current_port, None, folder).servers[0]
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

    from mistralai_vibe_local_harness.vibe._hook_config import (
        ForeignHookDefinition,
        compile_foreign_hooks,
    )
    from mistralai_vibe_local_harness.vibe._mcp_models import MCPNormalizedResult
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
    hooks = compile_foreign_hooks([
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
