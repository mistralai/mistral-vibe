"""An MCP App's requests to its own MCP server: who may call what."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
import json
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.vibe import (
    HarnessNotImplementedError,
    LocalRuntimeAdapterConfig,
)
from mistralai_vibe_local_harness.vibe._mcp_apps import mcp_app_fingerprint
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPNormalizedResult,
    MCPRemoteToolDescriptor,
    MCPRuntimeFailure,
    MCPToolDescriptor,
)
from mistralai_vibe_local_harness.vibe._mcp_naming import build_route_snapshot
from tests.app_server.test_unified_harness_backend_adapter import (
    _inert_adapter,
    _RecordingSession,
)
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server import _mcp_app_requests
from vibe.app_server._mcp_app_requests import (
    MAX_MCP_APP_INPUT_SCHEMA_BYTES,
    MAX_MCP_APP_RESOURCE_BYTES,
    ApprovalDecision,
    McpAppRequests,
)
from vibe.app_server._mcp_app_sources import McpAppSources
from vibe.app_server._session_backend_port import (
    MCPAuthorizationRef,
    ResolvedMCPCatalog,
    ResolvedMCPServerConfig,
    SessionBackendError,
)
from vibe.app_server._unified_permissions import UnifiedPermissionResolver
from vibe.app_server.models import (
    EffectCallDisplay,
    GenericEffectDetail,
    McpServerAppReference,
    PluginMcpAppReference,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    RunningEffectState,
)
from vibe.app_server.protocol import (
    McpAppCallToolParams,
    McpAppCallToolResponse,
    McpAppPluginSource,
    McpAppReadResourceParams,
    McpAppReadResourceResponse,
    McpAppServerSource,
    ProtocolErrorCode,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore

_SERVER = "charts"
_PLUGIN = "chart-kit"
_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"series": {"type": "array", "items": {"type": "integer"}}},
    "required": ["series"],
}


def _tool(
    name: str,
    *,
    visibility: list[str] | None = None,
    annotations: JsonValue = None,
    user_disabled: bool = False,
    input_schema: dict[str, JsonValue] | None = None,
) -> MCPToolDescriptor:
    ui: dict[str, JsonValue] = {"resourceUri": "ui://charts/chart"}
    if visibility is not None:
        ui["visibility"] = list(visibility)
    return MCPToolDescriptor(
        server_name=_SERVER,
        remote_name=name,
        group_name="mcp_charts",
        programmatic_name=name,
        display_name=f"{_SERVER}_{name}",
        description="",
        input_schema=_SCHEMA if input_schema is None else input_schema,
        output_schema=None,
        annotations=annotations,
        enabled=not user_disabled and visibility != ["app"],
        meta={"ui": ui},
        user_disabled=user_disabled,
        model_visible=visibility is None or "model" in visibility,
        app_visible=visibility is None or "app" in visibility,
    )


_TOOLS = (
    _tool("draw"),
    _tool("refresh", visibility=["app"]),
    _tool("peek", annotations={"readOnlyHint": True, "title": "Peek"}),
    _tool("model_only", visibility=["model"]),
    _tool("switched_off", user_disabled=True),
    _tool("app_only_switched_off", visibility=["app"], user_disabled=True),
)


class FakeMcpSession:
    """The Harness session's MCP calls, recording each call that reached it.

    ``rewrite`` is what its ``pre_tool_call`` hooks return for any call;
    ``gated`` records the arguments each gated call came with. ``servers``
    are the configs it runs, the one of a request's server handed to its
    ``admit`` before the request is recorded (a bare name for any other),
    with the tool as ``tools`` lists it then.
    """

    def __init__(
        self,
        resource: dict[str, JsonValue] | None = None,
        tools: tuple[MCPToolDescriptor, ...] = _TOOLS,
        rewrite: dict[str, JsonValue] | None = None,
        structured: JsonValue = None,
    ) -> None:
        self.tools = tools
        self.servers: tuple[Any, ...] = ()
        self._rewrite = rewrite
        self._structured: JsonValue = (
            {"points": 3} if structured is None else structured
        )
        self.gated: list[dict[str, JsonValue]] = []
        self.calls: list[tuple[str, str, dict[str, JsonValue]]] = []
        self.reads: list[tuple[str, str]] = []
        self._resource = resource or {
            "contents": [{"uri": "ui://charts/chart", "text": "<html></html>"}]
        }

    async def mcp_server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
        return self.tools if server_name == _SERVER else ()

    def contacted(self, server_name: str) -> Any:
        return next(
            (server for server in self.servers if server.name == server_name),
            SimpleNamespace(name=server_name),
        )

    async def read_mcp_resource(
        self, *, server_name: str, uri: str, admit: Callable[[Any], None]
    ) -> dict[str, JsonValue]:
        admit(self.contacted(server_name))
        self.reads.append((server_name, uri))
        return self._resource

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        self.gated.append(arguments)
        return arguments if self._rewrite is None else self._rewrite

    async def call_mcp_server_tool(
        self,
        *,
        server_name: str,
        remote_name: str,
        arguments: dict[str, JsonValue],
        admit: Callable[[Any, MCPToolDescriptor], None],
    ) -> MCPNormalizedResult:
        listed = next(
            (tool for tool in self.tools if tool.remote_name == remote_name), None
        )
        if listed is None:
            raise MCPRuntimeFailure("mcp_unknown_tool", "No such tool")
        admit(self.contacted(server_name), listed)
        self.calls.append((server_name, remote_name, arguments))
        return MCPNormalizedResult(
            content=({"type": "text", "text": "drawn"},),
            structured_content=self._structured,
        )


_PLUGIN_ROOT = Path("/plugins/chart-kit")


async def _passthrough[ResultT](call: Awaitable[ResultT]) -> ResultT:
    return await call


def _catalog(*servers: str) -> Any:
    entries = {
        name: SimpleNamespace(plugin_name=_PLUGIN, name=name) for name in servers
    }
    return SimpleNamespace(entry=entries.get, sources=lambda: ())


def _app_source(server: str) -> McpAppPluginSource | None:
    if server != _SERVER:
        return None
    return McpAppPluginSource(plugin_name=_PLUGIN, plugin_root=str(_PLUGIN_ROOT))


def _apps(
    session: FakeMcpSession,
    *,
    decision: ApprovalDecision = "ask",
    asked: list[str] | None = None,
) -> McpAppRequests:
    def approval(name: str) -> ApprovalDecision:
        if asked is not None:
            asked.append(name)
        return decision

    return McpAppRequests(
        session=session,
        app_source=_app_source,
        contacted_source=lambda server: _app_source(server.name),
        approval=approval,
        harness_call=_passthrough,
    )


_SERIES: dict[str, JsonValue] = {"series": [1, 2, 3]}


def _call(
    tool: str, arguments: dict[str, JsonValue] | None = None, *, server: str = _SERVER
) -> McpAppCallToolParams:
    arguments = _SERIES if arguments is None else arguments
    return McpAppCallToolParams(
        session_id="session-1", server=server, tool_name=tool, arguments=arguments
    )


def _code(exc: pytest.ExceptionInfo[SessionBackendError]) -> object:
    data = exc.value.data
    assert isinstance(data, dict)
    return data.get("code")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "code"),
    [
        (_call("draw", server="other"), "mcp_app_unknown_server"),
        (_call("erase"), "mcp_app_unknown_tool"),
        (_call("model_only"), "mcp_app_tool_not_app_visible"),
        (_call("draw", {"series": ["x"]}), "mcp_app_invalid_arguments"),
    ],
)
async def test_an_app_call_the_server_must_not_run_is_refused(
    call: McpAppCallToolParams, code: str
) -> None:
    """*Prepare*: A plugin server whose app asks for a call it may not make.
    *Do*: Call the tool through the app.
    *Assert*: The call is refused with its code and never reaches the server.
    """
    # Prepare
    session = FakeMcpSession()
    apps = _apps(session, decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(call)

    # Assert
    assert _code(refused) == code
    assert session.calls == []


@pytest.mark.asyncio
async def test_invalid_arguments_are_named_by_path_never_by_value() -> None:
    """*Prepare*: An app call whose argument holds a value the schema refuses.
    *Do*: Call the tool.
    *Assert*: The refusal names the failing path, and not the value.
    """
    # Prepare
    apps = _apps(FakeMcpSession(), decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw", {"series": ["secret-value"]}))

    # Assert
    assert "series/0" in str(refused.value)
    assert "secret-value" not in str(refused.value)


@pytest.mark.asyncio
async def test_a_denied_tool_is_refused() -> None:
    # Prepare
    session = FakeMcpSession()
    apps = _apps(session, decision="deny")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert _code(refused) == "mcp_app_tool_denied"
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["switched_off", "app_only_switched_off"])
async def test_a_tool_the_users_filters_switched_off_is_refused_even_when_allowed(
    tool: str,
) -> None:
    """*Prepare*: A tool the user's tool filters turned off, model-visible or
      app-only, in a session that allows every tool.
    *Do*: Call it through the app.
    *Assert*: It is denied and never reaches the server.
    """
    # Prepare
    session = FakeMcpSession()
    apps = _apps(session, decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call(tool))

    # Assert
    assert _code(refused) == "mcp_app_tool_denied"
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["draw", "refresh", "peek"])
async def test_an_app_call_runs_without_asking_when_the_session_asks(tool: str) -> None:
    """*Prepare*: A session that asks before a model's call to any tool: one
      the model and the app see, an app-only one, and a ``readOnlyHint`` one.
    *Do*: Call the tool through the app, with no approval.
    *Assert*: The server runs it, as an app's call runs in Vibe Work.
    """
    # Prepare
    session = FakeMcpSession()
    apps = _apps(session, decision="ask")

    # Do
    await apps.call_tool(_call(tool))

    # Assert
    assert session.calls == [(_SERVER, tool, _SERIES)]


@pytest.mark.asyncio
async def test_a_call_runs_and_returns_the_servers_result() -> None:
    """*Prepare*: An app-only tool the session asks about.
    *Do*: Call the tool.
    *Assert*: The server runs it, the policy is read under the config key a
      model call would use, and the result keeps the MCP field names.
    """
    # Prepare
    session = FakeMcpSession()
    asked: list[str] = []
    apps = _apps(session, decision="ask", asked=asked)

    # Do
    response = await apps.call_tool(_call("refresh"))

    # Assert
    assert session.calls == [(_SERVER, "refresh", {"series": [1, 2, 3]})]
    # Once before the hooks, once on the tool the call reaches.
    assert asked == ["charts_refresh", "charts_refresh"]
    assert response.model_dump(mode="json", by_alias=True) == {
        "result": {
            "content": [{"type": "text", "text": "drawn"}],
            "structuredContent": {"points": 3},
            "isError": False,
        }
    }


@pytest.mark.asyncio
async def test_a_result_whose_structured_content_is_no_object_is_refused() -> None:
    """*Prepare*: A server whose result's ``structuredContent`` is a list.
    *Do*: Call its tool.
    *Assert*: The call fails as the server's, since the MCP spec and clients
      take only an object there.
    """
    # Prepare
    apps = _apps(FakeMcpSession(structured=[1, 2]), decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert _code(refused) == "mcp_app_server_failed"


@pytest.mark.asyncio
async def test_each_call_logs_one_line_without_its_arguments(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Prepare
    apps = _apps(FakeMcpSession(), decision="allow")

    # Do
    with caplog.at_level(logging.INFO, logger="vibe.app_server._mcp_app_requests"):
        await apps.call_tool(_call("draw", {"series": [424242]}))

    # Assert
    [line] = [r.getMessage() for r in caplog.records if "mcp_app.call" in r.msg]
    assert "source=plugin" in line
    assert f"plugin={_PLUGIN}" in line
    assert f"server={_SERVER!r}" in line
    assert "tool='draw'" in line
    assert "outcome=ok" in line
    assert "duration_ms=" in line
    assert "424242" not in line


@pytest.mark.asyncio
async def test_a_call_logs_the_names_it_was_sent_quoted_and_cut(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: An app sending a megabyte server name and a tool name with a
      newline, which the session refuses.
    *Do*: Call.
    *Assert*: One short log line: the names are quoted, so the newline cannot
      start a forged line, and cut to 128 characters.
    """
    # Prepare
    apps = _apps(FakeMcpSession(), decision="allow")
    forged = "draw\nmcp_app.call source=plugin outcome=ok"

    # Do
    with (
        caplog.at_level(logging.INFO, logger="vibe.app_server._mcp_app_requests"),
        pytest.raises(SessionBackendError),
    ):
        await apps.call_tool(_call(forged, server="s" * 1_000_000))

    # Assert
    [line] = [r.getMessage() for r in caplog.records if "mcp_app.call" in r.msg]
    assert "\n" not in line
    assert f"server={'s' * 128!r}…" in line
    assert f"tool={forged!r}" in line
    assert len(line) < 512


@pytest.mark.asyncio
async def test_a_refused_call_logs_its_refusal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Prepare
    apps = _apps(FakeMcpSession(), decision="deny")

    # Do
    with (
        caplog.at_level(logging.INFO, logger="vibe.app_server._mcp_app_requests"),
        pytest.raises(SessionBackendError),
    ):
        await apps.call_tool(_call("draw"))

    # Assert
    assert "outcome=mcp_app_tool_denied" in caplog.text


@pytest.mark.asyncio
async def test_a_server_failure_is_reported_as_a_typed_error() -> None:
    # Prepare
    class FailingSession(FakeMcpSession):
        async def call_mcp_server_tool(
            self,
            *,
            server_name: str,
            remote_name: str,
            arguments: dict[str, JsonValue],
            admit: Callable[[Any, MCPToolDescriptor], None],
        ) -> MCPNormalizedResult:
            raise MCPRuntimeFailure("mcp_transport_failed", "connection closed")

    apps = _apps(FailingSession(), decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as failed:
        await apps.call_tool(_call("draw"))

    # Assert
    assert failed.value.data == {
        "code": "mcp_app_server_failed",
        "mcpCode": "mcp_transport_failed",
    }


@pytest.mark.asyncio
async def test_a_resource_is_read_from_the_plugin_server() -> None:
    # Prepare
    session = FakeMcpSession()
    apps = _apps(session)

    # Do
    response = await apps.read_resource(
        McpAppReadResourceParams(
            session_id="session-1", server=_SERVER, uri="ui://charts/chart"
        )
    )

    # Assert
    assert session.reads == [(_SERVER, "ui://charts/chart")]
    assert response.model_dump(mode="json", by_alias=True) == {
        "contents": [{"uri": "ui://charts/chart", "text": "<html></html>"}],
        "source": {
            "kind": "plugin",
            "pluginName": _PLUGIN,
            "pluginRoot": str(_PLUGIN_ROOT),
        },
    }


@pytest.mark.asyncio
async def test_a_resource_of_a_server_no_plugin_owns_is_refused() -> None:
    # Prepare
    session = FakeMcpSession()
    apps = _apps(session)

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.read_resource(
            McpAppReadResourceParams(
                session_id="session-1", server="user-server", uri="ui://x/y"
            )
        )

    # Assert
    assert _code(refused) == "mcp_app_unknown_server"
    assert session.reads == []


@pytest.mark.asyncio
async def test_a_resource_larger_than_5_mib_is_refused() -> None:
    # Prepare
    huge = "x" * MAX_MCP_APP_RESOURCE_BYTES
    apps = _apps(FakeMcpSession({"contents": [{"uri": "ui://c/c", "text": huge}]}))

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.read_resource(
            McpAppReadResourceParams(
                session_id="session-1", server=_SERVER, uri="ui://c/c"
            )
        )

    # Assert
    assert _code(refused) == "mcp_app_resource_too_large"


class _McpAppSession(_RecordingSession, FakeMcpSession):
    def __init__(self) -> None:
        _RecordingSession.__init__(self)
        FakeMcpSession.__init__(self)
        self.reconfigured: list[Any] = []

    async def reconfigure_mcp(self, catalog: Any, **_kwargs: Any) -> Any:
        """Takes the catalog and routes nothing, as a Runtime with no server up.

        Its servers are those its app requests reach from then on.
        """
        self.reconfigured.append(catalog)
        self.servers = catalog.servers
        return build_route_snapshot(
            catalog_revision=catalog.revision, resolved=[], sources=()
        )


def _resolver(tmp_path: Path, **tools: dict[str, Any]) -> UnifiedPermissionResolver:
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config(tools=tools))
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    return UnifiedPermissionResolver(manager, store, orchestrator)


def _server(
    name: str = _SERVER, *, owner: Any = "plugin", **changes: Any
) -> ResolvedMCPServerConfig:
    """A server of the merged catalog, a plugin's or (``owner="config"``) the user's."""
    server = ResolvedMCPServerConfig(
        name=name,
        transport="stdio",
        url=None,
        command="srv",
        args=(),
        cwd=Path("/srv"),
        env={},
        authorization=MCPAuthorizationRef(name, "authorization", "none", "", owner),
        prompt=None,
        startup_timeout_s=30.0,
        tool_timeout_s=60.0,
        sampling_enabled=False,
        disabled=False,
        disabled_tools=frozenset(),
    )
    return replace(server, **changes)


def _harness_server() -> Any:
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPAuthorizationRef as HarnessMCPAuthorizationRef,
        ResolvedMCPServerConfig as HarnessResolvedMCPServerConfig,
    )

    return HarnessResolvedMCPServerConfig(
        name=_SERVER,
        transport="stdio",
        command="srv",
        authorization=HarnessMCPAuthorizationRef(_SERVER, "f", "none", "rev-1"),
    )


def _pinned(*names: str) -> Any:
    """A session's plugin set holding ``names``."""
    return SimpleNamespace(
        materialized=SimpleNamespace(
            resolution=SimpleNamespace(
                plugins=tuple(SimpleNamespace(name=name) for name in names)
            )
        )
    )


def _adapter(
    tmp_path: Path,
    *,
    provided_tool_mode: Any = "ask",
    bypass_approval: bool = False,
    servers: tuple[ResolvedMCPServerConfig, ...] = (_server(),),
    pinned: tuple[str, ...] = (_PLUGIN,),
    session: _McpAppSession | None = None,
    runtime_type: str = "local",
    **tools: dict[str, Any],
) -> tuple[Any, _McpAppSession]:
    session = _McpAppSession() if session is None else session
    session.servers = servers
    # The session pinned the plugin from its install in ``install``.
    install = tmp_path / "install" / _PLUGIN
    adapter = _inert_adapter(
        session,
        None,
        str(tmp_path),
        permissions=_resolver(tmp_path, **tools),
        plugin_mcp=_catalog(_SERVER),
        mcp_catalog=ResolvedMCPCatalog(revision="catalog-1", servers=servers),
        mcp_authorization_adapter=SimpleNamespace(
            update_plugin_server_names=lambda _catalog: None
        ),
        plugin_provider=SimpleNamespace(
            bound=lambda _session_id: None,
            first_bound=lambda _session_id: None,
            source_root=lambda _session_id, name: install if name == _PLUGIN else None,
        ),
        plugins=_pinned(*pinned),
        adapter_config=replace(
            LocalRuntimeAdapterConfig(),
            provided_tool_mode=provided_tool_mode,
            bypass_approval=bypass_approval,
        ),
    )
    if runtime_type != "local":
        adapter.runtime_host = SimpleNamespace(runtime_type=runtime_type)
    return adapter, session


async def _dispatch_call(adapter: Any, tool: str) -> Any:
    return await adapter.dispatch_extension(
        "session/mcpApp/callTool",
        {
            "sessionId": "session-1",
            "server": _SERVER,
            "toolName": tool,
            "arguments": {"series": [1]},
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ask", "classify"], ids=["prompt", "smart-approve"])
async def test_a_session_that_asks_about_a_model_call_runs_the_app_call(
    tmp_path: Path, mode: str
) -> None:
    """*Prepare*: A session that prompts for tools, or whose classifier judges
      them, with no rule for this one.
    *Do*: Call the tool through the app.
    *Assert*: It runs without asking the user, as an app's call does in Vibe
      Work.
    """
    # Prepare
    adapter, session = _adapter(tmp_path, provided_tool_mode=mode)

    # Do
    result = await _dispatch_call(adapter, "draw")

    # Assert
    assert isinstance(result.response, McpAppCallToolResponse)
    assert session.calls == [(_SERVER, "draw", {"series": [1]})]


@pytest.mark.asyncio
async def test_an_always_rule_for_the_tool_runs_the_app_call(tmp_path: Path) -> None:
    # Prepare
    adapter, session = _adapter(
        tmp_path, provided_tool_mode="ask", charts_draw={"permission": "always"}
    )

    # Do
    result = await _dispatch_call(adapter, "draw")

    # Assert
    assert isinstance(result.response, McpAppCallToolResponse)
    assert session.calls == [(_SERVER, "draw", {"series": [1]})]


@pytest.mark.asyncio
async def test_a_never_rule_for_the_tool_denies_the_app_call(tmp_path: Path) -> None:
    # Prepare
    adapter, session = _adapter(
        tmp_path, provided_tool_mode="ask", charts_draw={"permission": "never"}
    )

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await _dispatch_call(adapter, "draw")

    # Assert
    assert _code(refused) == "mcp_app_tool_denied"
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "bypass"), [("allow", False), ("ask", True)], ids=["allow", "bypass"]
)
async def test_an_auto_approving_session_runs_the_app_call(
    tmp_path: Path, mode: str, bypass: bool
) -> None:
    # Prepare
    adapter, session = _adapter(
        tmp_path, provided_tool_mode=mode, bypass_approval=bypass
    )

    # Do
    await _dispatch_call(adapter, "draw")

    # Assert
    assert session.calls == [(_SERVER, "draw", {"series": [1]})]


@pytest.mark.asyncio
async def test_a_session_that_denies_tools_denies_the_app_call(tmp_path: Path) -> None:
    # Prepare
    adapter, session = _adapter(tmp_path, provided_tool_mode="deny")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await _dispatch_call(adapter, "draw")

    # Assert
    assert _code(refused) == "mcp_app_tool_denied"


@pytest.mark.asyncio
async def test_a_server_the_user_configured_under_the_name_is_served_as_theirs(
    tmp_path: Path,
) -> None:
    """*Prepare*: A user's config server that took a plugin server's name.
    *Do*: Read its app's resource.
    *Assert*: The user's server answers, named with its fingerprint: it wins
      the name, as in the merge.
    """
    # Prepare
    user_server = _server(owner="config")
    adapter, session = _adapter(tmp_path, servers=(user_server,))
    fingerprint = mcp_app_fingerprint(user_server)

    # Do
    result = await adapter.dispatch_extension(
        "session/mcpApp/readResource",
        {"sessionId": "session-1", "server": _SERVER, "uri": "ui://charts/chart"},
    )

    # Assert
    assert result.response.source == McpAppServerSource(
        server=_SERVER, fingerprint=fingerprint
    )
    assert session.reads == [(_SERVER, "ui://charts/chart")]


@pytest.mark.asyncio
async def test_the_adapter_reads_a_resource_of_the_plugin_server(
    tmp_path: Path,
) -> None:
    # Prepare
    adapter, _ = _adapter(tmp_path)

    # Do
    result = await adapter.dispatch_extension(
        "session/mcpApp/readResource",
        {"sessionId": "session-1", "server": _SERVER, "uri": "ui://charts/chart"},
    )

    # Assert
    response = result.response
    assert isinstance(response, McpAppReadResourceResponse)
    assert response.contents[0]["text"] == "<html></html>"
    assert response.source == McpAppPluginSource(
        plugin_name=_PLUGIN, plugin_root=str(tmp_path / "install" / _PLUGIN)
    )


@pytest.mark.parametrize(
    ("owner", "app"),
    [
        (
            "plugin",
            PluginMcpAppReference(
                kind="plugin",
                resource_uri="ui://charts/chart",
                plugin_name=_PLUGIN,
                server=_SERVER,
            ),
        ),
        (
            "config",
            McpServerAppReference(
                kind="mcp_server", resource_uri="ui://charts/chart", server=_SERVER
            ),
        ),
    ],
    ids=["plugin", "user-config"],
)
def test_the_mcp_projection_names_the_app_of_a_call(
    tmp_path: Path, owner: str, app: object
) -> None:
    """*Prepare*: A session running a server whose tool has an app: a plugin's
      own, or one of the user's config.
    *Do*: Project the MCP route snapshot, then show a call to that tool.
    *Assert*: The call's effect names the app, as the server's owner's kind.
    """
    # Prepare
    adapter, _ = _adapter(tmp_path, servers=(_server(owner=owner),))
    meta: JsonValue = {"ui": {"resourceUri": "ui://charts/chart"}}
    snapshot = build_route_snapshot(
        catalog_revision="catalog-1",
        resolved=[(_harness_server(), (MCPRemoteToolDescriptor("draw", meta=meta),))],
        sources=(),
    )
    effect = PublicEffectEntry(
        id="effect-1",
        session_id="session-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        title="mcp_charts.draw",
        detail=GenericEffectDetail(
            tool_name="mcp_charts.draw",
            display=EffectCallDisplay(
                summary="draw", verb="Running", message="draw", status_text="draw"
            ),
        ),
        state=RunningEffectState(),
    )

    # Do
    adapter._project_mcp(snapshot)
    [entry] = adapter._mcp_apps.apply([effect])

    # Assert
    assert entry.detail.mcp_app == app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "project_plugin", [False, True], ids=["installed-plugin", "project-plugin"]
)
async def test_target_session_excludes_plugin_mcp_apps_while_keeping_plugin_ownership(
    tmp_path: Path, project_plugin: bool
) -> None:
    """*Prepare*: A target Session whose merged catalog includes an installed
      or project plugin MCP server with an app.
    *Do*: Project MCP routes and send ``readResource`` and ``callTool`` for
      that server.
    *Assert*: Model calls keep their ``plugin_name`` owner but emit no
      ``mcp_app`` metadata, both MCP App RPCs refuse with
      ``mcp_app_unknown_server`` without contacting the server, and
      ``contacted_source`` also rejects the plugin server.
    """
    # Prepare
    server = _server(owner="plugin", project_plugin=project_plugin)
    adapter, session = _adapter(tmp_path, servers=(server,), runtime_type="target")
    meta: JsonValue = {"ui": {"resourceUri": "ui://charts/chart"}}
    snapshot = build_route_snapshot(
        catalog_revision="catalog-1",
        resolved=[(_harness_server(), (MCPRemoteToolDescriptor("draw", meta=meta),))],
        sources=(),
    )
    created_at = adapter._plugin_owners._opened_at + 1
    effect = PublicEffectEntry(
        id="effect-1",
        session_id="session-1",
        created_at=created_at,
        updated_at=created_at,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        title="mcp_charts.draw",
        detail=GenericEffectDetail(
            tool_name="mcp_charts.draw",
            display=EffectCallDisplay(
                summary="draw", verb="Running", message="draw", status_text="draw"
            ),
        ),
        state=RunningEffectState(),
    )

    # Do
    adapter._project_mcp(snapshot)
    [with_app] = adapter._mcp_apps.apply([effect])
    [with_owner] = adapter._plugin_owners.apply([effect])
    with pytest.raises(SessionBackendError) as read_refused:
        await adapter.dispatch_extension(
            "session/mcpApp/readResource",
            {"sessionId": "session-1", "server": _SERVER, "uri": "ui://charts/chart"},
        )
    with pytest.raises(SessionBackendError) as call_refused:
        await _dispatch_call(adapter, "draw")

    # Assert
    assert with_app.detail.mcp_app is None
    assert with_owner.detail.plugin_name == _PLUGIN
    assert _code(read_refused) == "mcp_app_unknown_server"
    assert _code(call_refused) == "mcp_app_unknown_server"
    assert session.reads == []
    assert session.calls == []
    assert adapter._mcp_app_requests().contacted_source(server) is None


@pytest.mark.asyncio
async def test_target_session_allows_configured_mcp_apps_shadowing_a_plugin_name(
    tmp_path: Path,
) -> None:
    """*Prepare*: A target Session where a user-configured server won the same
      name as a plugin server.
    *Do*: Project MCP routes and dispatch ``readResource`` and ``callTool``.
    *Assert*: The configured server keeps its MCP App annotation and both
      MCP App RPCs succeed.
    """
    # Prepare
    server = _server(owner="config")
    adapter, session = _adapter(tmp_path, servers=(server,), runtime_type="target")
    meta: JsonValue = {"ui": {"resourceUri": "ui://charts/chart"}}
    snapshot = build_route_snapshot(
        catalog_revision="catalog-1",
        resolved=[(_harness_server(), (MCPRemoteToolDescriptor("draw", meta=meta),))],
        sources=(),
    )
    effect = PublicEffectEntry(
        id="effect-1",
        session_id="session-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        title="mcp_charts.draw",
        detail=GenericEffectDetail(
            tool_name="mcp_charts.draw",
            display=EffectCallDisplay(
                summary="draw", verb="Running", message="draw", status_text="draw"
            ),
        ),
        state=RunningEffectState(),
    )

    # Do
    adapter._project_mcp(snapshot)
    [with_app] = adapter._mcp_apps.apply([effect])
    read = await adapter.dispatch_extension(
        "session/mcpApp/readResource",
        {"sessionId": "session-1", "server": _SERVER, "uri": "ui://charts/chart"},
    )
    call = await _dispatch_call(adapter, "draw")

    # Assert
    assert with_app.detail.mcp_app == McpServerAppReference(
        kind="mcp_server", resource_uri="ui://charts/chart", server=_SERVER
    )
    assert isinstance(read.response, McpAppReadResourceResponse)
    assert isinstance(call.response, McpAppCallToolResponse)
    assert session.reads == [(_SERVER, "ui://charts/chart")]
    assert session.calls == [(_SERVER, "draw", {"series": [1]})]


def _schema_ref_tool(ref: str) -> MCPToolDescriptor:
    return _tool(
        "draw", input_schema={"type": "object", "properties": {"series": {"$ref": ref}}}
    )


@pytest.mark.asyncio
async def test_an_http_ref_in_the_input_schema_is_never_fetched() -> None:
    """*Prepare*: A local HTTP listener, and a tool whose schema refers to it.
    *Do*: Call the tool through the app.
    *Assert*: The call is refused as invalid and the listener saw no request.
    """
    # Prepare
    connections: list[object] = []

    async def record(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        connections.append(reader)
        writer.close()

    listener = await asyncio.start_server(record, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    session = FakeMcpSession(
        tools=(_schema_ref_tool(f"http://127.0.0.1:{port}/schema.json"),)
    )
    apps = _apps(session, decision="allow")

    # Do
    try:
        with pytest.raises(SessionBackendError) as refused:
            await apps.call_tool(_call("draw"))
        await asyncio.sleep(0.05)
    finally:
        listener.close()
        await listener.wait_closed()

    # Assert
    assert _code(refused) == "mcp_app_invalid_arguments"
    assert connections == []
    assert session.calls == []


@pytest.mark.asyncio
async def test_a_file_ref_in_the_input_schema_is_never_read(tmp_path: Path) -> None:
    """*Prepare*: A schema file that would accept the call, and a tool whose
      schema refers to it.
    *Do*: Call the tool through the app.
    *Assert*: The call is refused: the file was not used to validate it.
    """
    # Prepare
    accepting = tmp_path / "schema.json"
    accepting.write_text("{}", encoding="utf-8")
    session = FakeMcpSession(tools=(_schema_ref_tool(accepting.as_uri()),))
    apps = _apps(session, decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert _code(refused) == "mcp_app_invalid_arguments"
    assert session.calls == []


@pytest.mark.asyncio
async def test_a_ref_the_schema_holds_itself_still_validates() -> None:
    # Prepare
    tool = _tool(
        "draw",
        input_schema={
            "type": "object",
            "$defs": {"series": {"type": "array", "items": {"type": "integer"}}},
            "properties": {"series": {"$ref": "#/$defs/series"}},
        },
    )
    session = FakeMcpSession(tools=(tool,))
    apps = _apps(session, decision="allow")

    # Do
    await apps.call_tool(_call("draw"))
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw", {"series": ["x"]}))

    # Assert
    assert len(session.calls) == 1
    assert _code(refused) == "mcp_app_invalid_arguments"


@pytest.mark.asyncio
async def test_an_input_schema_over_256_kib_is_refused() -> None:
    # Prepare
    huge: dict[str, JsonValue] = {
        "type": "object",
        "description": "x" * MAX_MCP_APP_INPUT_SCHEMA_BYTES,
    }
    session = FakeMcpSession(tools=(_tool("draw", input_schema=huge),))
    apps = _apps(session, decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert _code(refused) == "mcp_app_invalid_arguments"
    assert session.calls == []


@pytest.mark.asyncio
async def test_arguments_are_validated_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    threads: list[object] = []
    to_thread = asyncio.to_thread

    async def recording(function: Any, /, *args: Any) -> Any:
        threads.append(function)
        return await to_thread(function, *args)

    monkeypatch.setattr(asyncio, "to_thread", recording)
    apps = _apps(FakeMcpSession(), decision="allow")

    # Do
    await apps.call_tool(_call("draw"))

    # Assert
    assert [getattr(function, "__name__", None) for function in threads] == [
        "_validate_arguments"
    ]


class _NoMcpRuntimeSession(FakeMcpSession):
    async def mcp_server_tools(self, server_name: str) -> tuple[MCPToolDescriptor, ...]:
        raise HarnessNotImplementedError("MCP is not configured on this Runtime")

    async def read_mcp_resource(
        self, *, server_name: str, uri: str, admit: Callable[[Any], None]
    ) -> dict[str, JsonValue]:
        raise HarnessNotImplementedError("MCP is not configured on this Runtime")


@pytest.mark.asyncio
async def test_a_session_without_an_mcp_runtime_refuses_as_unavailable() -> None:
    # Prepare
    apps = _apps(_NoMcpRuntimeSession(), decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as call_refused:
        await apps.call_tool(_call("draw"))
    with pytest.raises(SessionBackendError) as read_refused:
        await apps.read_resource(
            McpAppReadResourceParams(
                session_id="session-1", server=_SERVER, uri="ui://charts/chart"
            )
        )

    # Assert
    assert (_code(call_refused), _code(read_refused)) == (
        "mcp_app_unavailable",
        "mcp_app_unavailable",
    )
    assert call_refused.value.expected


@pytest.mark.asyncio
async def test_a_plugin_the_session_no_longer_runs_serves_no_app(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session whose pinned set no longer holds the plugin, though
      its install folder is still recorded.
    *Do*: Read the app's resource.
    *Assert*: The server is refused as unknown and never reached.
    """
    # Prepare
    adapter, session = _adapter(tmp_path, pinned=())

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await adapter.dispatch_extension(
            "session/mcpApp/readResource",
            {"sessionId": "session-1", "server": _SERVER, "uri": "ui://charts/chart"},
        )

    # Assert
    assert _code(refused) == "mcp_app_unknown_server"
    assert session.reads == []


def _user_server_apps(
    session: FakeMcpSession, *, decision: ApprovalDecision
) -> McpAppRequests:
    """Requests to the user's server ``_SERVER``, with fingerprint ``"f"``."""
    source = McpAppServerSource(server=_SERVER, fingerprint="f")
    return replace(
        _apps(session, decision=decision),
        app_source=lambda _server: source,
        contacted_source=lambda _server: source,
    )


@pytest.mark.asyncio
async def test_a_user_server_call_is_logged_as_such(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Prepare
    apps = _user_server_apps(FakeMcpSession(), decision="allow")

    # Do
    with caplog.at_level(logging.INFO, logger="vibe.app_server._mcp_app_requests"):
        await apps.call_tool(_call("draw"))

    # Assert
    [line] = [r.getMessage() for r in caplog.records if "mcp_app.call" in r.msg]
    assert "source=mcp_server plugin=None" in line


@pytest.mark.asyncio
async def test_a_user_servers_app_runs_with_no_prior_grant() -> None:
    """*Prepare*: A server of the user's config, in a session that asks.
    *Do*: Read its app's resource and call its tool, with nothing granted.
    *Assert*: Both reach the server: adding it to the config was the consent,
      as installing a plugin is.
    """
    # Prepare
    session = FakeMcpSession()
    apps = _user_server_apps(session, decision="ask")

    # Do
    read = await apps.read_resource(
        McpAppReadResourceParams(
            session_id="session-1", server=_SERVER, uri="ui://charts/chart"
        )
    )
    await apps.call_tool(_call("draw"))

    # Assert
    assert read.source == McpAppServerSource(server=_SERVER, fingerprint="f")
    assert session.reads == [(_SERVER, "ui://charts/chart")]
    assert session.calls == [(_SERVER, "draw", _SERIES)]


class _ReloadDuringReadSession(_McpAppSession):
    """A Runtime that awaits ``during`` once a read has reached its server."""

    def __init__(self) -> None:
        super().__init__()
        self.during: Callable[[], Awaitable[object]] | None = None

    async def read_mcp_resource(
        self, *, server_name: str, uri: str, admit: Callable[[Any], None]
    ) -> dict[str, JsonValue]:
        result = await super().read_mcp_resource(
            server_name=server_name, uri=uri, admit=admit
        )
        if self.during is not None:
            await self.during()
        return result


def _read_params() -> dict[str, JsonValue]:
    return {"sessionId": "session-1", "server": _SERVER, "uri": "ui://charts/chart"}


@pytest.mark.asyncio
async def test_a_read_is_named_after_the_server_it_reached_when_a_reload_lands(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session running a server of the user's config, whose config
      reloads to another server under the same name while the app's page is
      read from the first.
    *Do*: Read the app's resource.
    *Assert*: The response names the server that answered, whose fingerprint
      keys the app's origin and storage, not the one the reload put in place.
    """
    # Prepare
    before = _server(owner="config")
    after = _server(owner="config", command="other-srv")
    session = _ReloadDuringReadSession()
    adapter, _ = _adapter(tmp_path, servers=(before,), session=session)
    session.during = lambda: adapter.reconfigure_mcp(
        ResolvedMCPCatalog(revision="catalog-2", servers=(after,)),
        force_remote_discovery=False,
    )

    # Do
    result = await adapter.dispatch_extension(
        "session/mcpApp/readResource", _read_params()
    )

    # Assert
    assert adapter._mcp_app_sources.source(_SERVER) == McpAppServerSource(
        server=_SERVER, fingerprint=mcp_app_fingerprint(after)
    )
    assert result.response.source == McpAppServerSource(
        server=_SERVER, fingerprint=mcp_app_fingerprint(before)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("request_kind", ["read", "call"])
async def test_a_request_reaching_a_server_the_session_does_not_name_is_refused(
    tmp_path: Path, request_kind: str
) -> None:
    """*Prepare*: A session whose Runtime already runs a reloaded server under
      a name while the session's catalog still names the previous one.
    *Do*: Read the app's resource, or call its tool.
    *Assert*: Refused as an unknown server before the server sees it: the
      response could name neither for sure.
    """
    # Prepare
    adapter, session = _adapter(tmp_path, servers=(_server(owner="config"),))
    session.servers = (_server(owner="config", command="other-srv"),)

    # Do
    with pytest.raises(SessionBackendError) as refused:
        if request_kind == "read":
            await adapter.dispatch_extension(
                "session/mcpApp/readResource", _read_params()
            )
        else:
            await _dispatch_call(adapter, "draw")

    # Assert
    assert _code(refused) == "mcp_app_unknown_server"
    assert (session.reads, session.calls) == ([], [])


class _ReloadDuringHooksSession(FakeMcpSession):
    """A Runtime whose config reloads while an app call's hooks run."""

    def __init__(self, reloaded: tuple[MCPToolDescriptor, ...]) -> None:
        super().__init__()
        self._reloaded = reloaded

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        self.tools = self._reloaded
        return await super().gate_mcp_app_tool_call(
            server_name=server_name, remote_name=remote_name, arguments=arguments
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reloaded", "code"),
    [
        (_tool("draw", visibility=["model"]), "mcp_app_tool_not_app_visible"),
        (_tool("draw", user_disabled=True), "mcp_app_tool_denied"),
        (_tool("draw", input_schema={"type": "object"}), "mcp_app_invalid_arguments"),
    ],
    ids=["hidden-from-apps", "disabled", "schema-changed"],
)
async def test_a_call_a_reload_changes_during_its_hooks_is_judged_as_it_reaches(
    reloaded: MCPToolDescriptor, code: str
) -> None:
    """*Prepare*: A tool its app may call, which a config reload during the
      call's ``pre_tool_call`` hooks hides from apps, disables or gives
      another input schema.
    *Do*: Call it through the app.
    *Assert*: The call is judged on the tool as the server lists it when the
      call reaches it: refused, and never run.
    """
    # Prepare
    session = _ReloadDuringHooksSession((reloaded,))
    apps = _apps(session, decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert _code(refused) == code
    assert session.gated == [_SERIES]
    assert session.calls == []


@pytest.mark.asyncio
async def test_a_connector_serves_no_app_through_these_methods(tmp_path: Path) -> None:
    """*Prepare*: A session whose only other source is a connector, named as
      the connector catalogue names it.
    *Do*: Read a resource of that name.
    *Assert*: It is no server of the session's config or plugins: refused.
    """
    # Prepare
    adapter, session = _adapter(tmp_path)

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await adapter.dispatch_extension(
            "session/mcpApp/readResource",
            {"sessionId": "session-1", "server": "linear", "uri": "ui://linear/x"},
        )

    # Assert
    assert _code(refused) == "mcp_app_unknown_server"
    assert session.reads == []


_REFUSAL_CODES = Path(__file__).parent / "fixtures" / "mcp_app_refusal_codes.json"


def test_the_refusal_codes_are_the_ones_clients_know() -> None:
    """The fixture the TypeScript contract test reads lists every refusal code."""
    codes = sorted(
        value
        for name, value in vars(_mcp_app_requests).items()
        if name.isupper() and isinstance(value, str) and value.startswith("mcp_app_")
    )

    assert codes == json.loads(_REFUSAL_CODES.read_text(encoding="utf-8"))


def _sources(
    *servers: ResolvedMCPServerConfig, pinned: tuple[str, ...] = (_PLUGIN,)
) -> McpAppSources:
    catalog = ResolvedMCPCatalog(revision="catalog-1", servers=servers)
    provider: Any = SimpleNamespace(source_root=lambda _session_id, _name: _PLUGIN_ROOT)
    return McpAppSources(
        merged_catalog=lambda: catalog,
        plugin_mcp=lambda: _catalog(_SERVER),
        plugin_provider=lambda: provider,
        pinned_plugin_names=lambda: frozenset(pinned),
        session_id="session-1",
    )


def test_a_plugin_server_is_served_as_its_plugins() -> None:
    assert _sources(_server()).source(_SERVER) == McpAppPluginSource(
        plugin_name=_PLUGIN, plugin_root=str(_PLUGIN_ROOT)
    )


def test_a_project_plugins_server_gets_its_servers_origin_as_a_config_server_does() -> (
    None
):
    """A project plugin ships in the repository and was never installed."""
    server = _server(project_plugin=True)

    assert _sources(server).source(_SERVER) == McpAppServerSource(
        server=_SERVER, fingerprint=mcp_app_fingerprint(server)
    )


@pytest.mark.parametrize(
    "server",
    [
        _server(owner="config"),
        _server(
            owner="config",
            transport="streamable-http",
            command=None,
            cwd=None,
            url="https://charts.example/mcp",
        ),
    ],
    ids=["stdio", "http"],
)
def test_a_user_server_is_served_with_its_fingerprint_only(
    server: ResolvedMCPServerConfig,
) -> None:
    """Its command line or URL stays on the host: no client shows it."""
    source = _sources(server).source(_SERVER)

    assert isinstance(source, McpAppServerSource)
    assert source.model_dump(by_alias=True) == {
        "kind": "mcp_server",
        "server": _SERVER,
        "fingerprint": mcp_app_fingerprint(server),
    }


def test_a_disabled_user_entry_that_took_a_plugins_name_serves_no_app() -> None:
    """*Prepare*: The user's config disables a server named as a plugin's; the
      merge gives the name to the user's entry, so the Runtime runs neither.
    *Do*: Ask whose server the name is.
    *Assert*: Nobody's: the plugin's server is not run under that name.
    """
    assert _sources(_server(owner="config", disabled=True)).source(_SERVER) is None


@pytest.mark.parametrize(
    "sources",
    [
        pytest.param(_sources(), id="not-in-the-catalog"),
        pytest.param(_sources(_server(), pinned=()), id="plugin-no-longer-pinned"),
        pytest.param(_sources(_server(disabled=True)), id="disabled"),
    ],
)
def test_a_server_the_session_does_not_run_serves_no_app(sources: Any) -> None:
    assert sources.source(_SERVER) is None


@pytest.mark.skipif(sys.platform == "win32", reason="needs symbolic links")
def test_a_user_servers_fingerprint_follows_what_its_path_resolves_to(
    tmp_path: Path,
) -> None:
    """*Prepare*: A user server whose command is a symlink, as a toolchain
      manager lays one out, in a catalog that does not change.
    *Do*: Read its source, repoint the link (an upgrade), read it again.
    *Assert*: Each read reports the fingerprint computed then: the new code
      gets an origin of its own.
    """
    # Prepare
    versions = [tmp_path / "1.0" / "node", tmp_path / "2.0" / "node"]
    for program in versions:
        program.parent.mkdir()
        program.write_text("#!/bin/sh\n", encoding="utf-8")
    link = tmp_path / "bin" / "node"
    link.parent.mkdir()
    link.symlink_to(versions[0])
    server = _server(owner="config", command=str(link), cwd=tmp_path)
    sources = _sources(server)

    # Do
    before = sources.source(_SERVER)
    link.unlink()
    link.symlink_to(versions[1])
    after = sources.source(_SERVER)

    # Assert
    assert isinstance(before, McpAppServerSource)
    assert isinstance(after, McpAppServerSource)
    assert before.fingerprint != after.fingerprint
    assert after.fingerprint == mcp_app_fingerprint(server)


@pytest.mark.parametrize("remote_name", ["draw", "show-chart", "2d"])
def test_an_app_call_is_judged_under_the_name_a_model_call_is(
    tmp_path: Path, remote_name: str
) -> None:
    """*Prepare*: A routed tool, whose name is or is not an identifier.
    *Do*: Publish its route, and check an app's call to that tool.
    *Assert*: Both use one config name, so one rule answers both calls.
    """
    from vibe.app_server._unified_harness_backend_adapter import _published_mcp_names

    # Prepare
    adapter, _ = _adapter(tmp_path)
    asked: list[str] = []
    apps = replace(
        adapter._mcp_app_requests(), approval=lambda name: asked.append(name) or "allow"
    )
    snapshot = build_route_snapshot(
        catalog_revision="catalog-1",
        resolved=[(_harness_server(), (MCPRemoteToolDescriptor(remote_name),))],
        sources=(),
    )
    [tool] = snapshot.tools

    # Do
    published = _published_mcp_names(snapshot)
    apps._refuse_denied(tool, _call(remote_name))

    # Assert
    assert asked == list(published.values())


@pytest.mark.asyncio
async def test_a_reconfigure_moves_a_name_to_the_server_it_now_runs(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session running the plugin's server under a name.
    *Do*: Reconfigure it so a server of the user's config takes the name.
    *Assert*: The app's request is now answered as the user's server's: the
      sources follow the catalog the session's Runtime was given.
    """
    # Prepare
    adapter, session = _adapter(tmp_path)
    user_server = _server(owner="config")
    before = adapter._mcp_app_sources.source(_SERVER)

    # Do
    await adapter.reconfigure_mcp(
        ResolvedMCPCatalog(revision="catalog-2", servers=(user_server,)),
        force_remote_discovery=False,
    )
    after = adapter._mcp_app_sources.source(_SERVER)

    # Assert
    assert [server.name for server in session.reconfigured[0].servers] == [_SERVER]
    assert isinstance(before, McpAppPluginSource)
    assert after == McpAppServerSource(
        server=_SERVER, fingerprint=mcp_app_fingerprint(user_server)
    )


@pytest.mark.asyncio
async def test_a_relocation_moves_a_name_to_the_server_the_new_context_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: Any
) -> None:
    """*Prepare*: A session whose catalog runs no server under a name, and the
      context of its new worktree, whose catalog gives the name to a server
      of the user's config.
    *Do*: Adopt the relocated context.
    *Assert*: The name is now the user's server's: a context swap carries its
      catalog with it.
    """
    from tests.app_server.test_unified_harness_backend_adapter import (
        _unified_adapter_with_real_context,
    )

    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    (tmp_path / "origin").mkdir()
    (tmp_path / "moved").mkdir()
    adapter, _ = await _unified_adapter_with_real_context(
        tmp_path / "origin", _McpAppSession(), process_services=process_services
    )
    incoming, derivation = await _unified_adapter_with_real_context(
        tmp_path / "moved", _McpAppSession(), process_services=process_services
    )
    user_server = _server(owner="config")
    moved = replace(
        incoming._context,
        mcp_catalog=ResolvedMCPCatalog(revision="moved", servers=(user_server,)),
    )
    before = adapter._mcp_app_sources.source(_SERVER)

    # Do
    await adapter.adopt_relocated_context(
        moved, derivation, git_trust=moved.harness_files.trust_store
    )
    after = adapter._mcp_app_sources.source(_SERVER)

    # Assert
    assert before is None
    assert after == McpAppServerSource(
        server=_SERVER, fingerprint=mcp_app_fingerprint(user_server)
    )


class _HookDeniedSession(FakeMcpSession):
    """A Runtime whose ``pre_tool_call`` hook denies the app's call."""

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied

        raise MCPAppToolDenied("no deletes")


@pytest.mark.asyncio
async def test_a_call_a_hook_denies_is_refused_as_denied() -> None:
    # Prepare
    apps = _apps(_HookDeniedSession(), decision="allow")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert refused.value.code is ProtocolErrorCode.FORBIDDEN
    assert refused.value.data == {"code": "mcp_app_tool_denied"}
    assert "no deletes" in str(refused.value)


@pytest.mark.asyncio
async def test_a_hook_deny_refuses_the_call_before_the_policy_is_read() -> None:
    """*Prepare*: A tool the approval policy asks about, and a ``pre_tool``
      hook that denies the app's call.
    *Do*: Call the tool through the app.
    *Assert*: The call is refused as denied; the approval policy is never
      consulted, and the server never called.
    """
    # Prepare
    session = _HookDeniedSession()
    asked: list[str] = []
    apps = _apps(session, decision="ask", asked=asked)

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert _code(refused) == "mcp_app_tool_denied"
    assert asked == []
    assert session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["ask", "allow"])
async def test_a_hook_rewrite_the_schema_refuses_never_reaches_the_server(
    decision: ApprovalDecision,
) -> None:
    """*Prepare*: A ``pre_tool`` hook that rewrites a valid call into arguments
      the tool's ``inputSchema`` refuses.
    *Do*: Call the tool through the app.
    *Assert*: The call is refused as invalid arguments, saying the hook
      rewrote them, before the policy is read; the server is never called.
    """
    # Prepare
    session = FakeMcpSession(rewrite={"series": "two", "extra": True})
    asked: list[str] = []
    apps = _apps(session, decision=decision, asked=asked)

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert refused.value.code is ProtocolErrorCode.INVALID_PARAMS
    assert _code(refused) == "mcp_app_invalid_arguments"
    assert "pre_tool hook" in str(refused.value)
    assert asked == []
    assert session.gated == [_SERIES]
    assert session.calls == []


class _InPlaceRewriteSession(FakeMcpSession):
    """A ``pre_tool`` hook that edits the arguments it got and returns them."""

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        self.gated.append(dict(arguments))
        arguments["series"] = "two"
        return arguments


@pytest.mark.asyncio
async def test_a_hook_that_edits_the_arguments_in_place_is_checked_too() -> None:
    """*Prepare*: A ``pre_tool`` hook that edits the app's arguments in place,
      into ones the tool's ``inputSchema`` refuses, and returns the same dict.
    *Do*: Call the tool through the app.
    *Assert*: The call is refused as invalid arguments; the server is never
      called.
    """
    # Prepare
    session = _InPlaceRewriteSession()
    apps = _apps(session, decision="allow", asked=[])

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await apps.call_tool(_call("draw"))

    # Assert
    assert _code(refused) == "mcp_app_invalid_arguments"
    assert session.calls == []


@pytest.mark.asyncio
async def test_the_server_gets_the_arguments_a_hook_rewrote() -> None:
    """*Prepare*: A tool the approval policy asks about, and a ``pre_tool``
      hook that rewrites the app's arguments into other valid ones.
    *Do*: Call the tool.
    *Assert*: The server runs it with the rewritten arguments, unasked.
    """
    # Prepare
    rewritten: dict[str, JsonValue] = {"series": [9]}
    session = FakeMcpSession(rewrite=rewritten)
    apps = _apps(session, decision="ask")

    # Do
    await apps.call_tool(_call("draw"))

    # Assert
    assert session.calls == [(_SERVER, "draw", rewritten)]
