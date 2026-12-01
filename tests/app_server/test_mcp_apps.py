from __future__ import annotations

from dataclasses import replace

from pydantic import JsonValue, ValidationError
import pytest

from mistralai_vibe_local_harness.vibe import (
    MCP_DISCOVERY_PENDING,
    MCPRouteSnapshot,
    MCPSourceState,
    ResolvedConnector as HarnessResolvedConnector,
    ResolvedConnectorCatalog as HarnessResolvedConnectorCatalog,
    ResolvedConnectorSelection,
    ResolvedConnectorTool as HarnessResolvedConnectorTool,
)
from mistralai_vibe_local_harness.vibe._connector_naming import build_connector_snapshot
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPAuthorizationRef,
    MCPRemoteToolDescriptor,
    ResolvedMCPServerConfig,
)
from mistralai_vibe_local_harness.vibe._mcp_naming import build_route_snapshot
from vibe.app_server._mcp_apps import McpApp, SessionMcpApps
from vibe.app_server._session_backend_port import (
    ResolvedConnector,
    ResolvedConnectorCatalog,
    ResolvedConnectorTool,
)
from vibe.app_server.models import (
    EffectCallDisplay,
    GenericEffectDetail,
    McpAppReference,
    McpServerAppReference,
    PluginMcpAppReference,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    RunningEffectState,
)
from vibe.app_server.protocol import McpAppPluginSource

_TOOL = "connector_charts.show_chart"
_APP = McpAppReference(
    resource_uri="ui://charts/chart",
    connector_id="charts-id",
    connector_name="charts",
    connector_display_name="Charts",
)


def _catalog(uri: str | None) -> ResolvedConnectorCatalog:
    return ResolvedConnectorCatalog(
        provider_fingerprint="provider",
        revision=f"catalog-{uri}",
        connectors=(
            ResolvedConnector(
                raw_id="charts-id",
                alias="charts",
                display_name="Charts",
                ready=True,
                auth_action="none",
                tools=(ResolvedConnectorTool("show_chart", None, {}, uri),),
            ),
        ),
    )


def _routes(apps: SessionMcpApps, catalog: ResolvedConnectorCatalog) -> None:
    snapshot = build_connector_snapshot(
        HarnessResolvedConnectorCatalog(
            revision=catalog.revision,
            connectors=tuple(
                HarnessResolvedConnector(
                    raw_id=connector.raw_id,
                    alias=connector.alias,
                    display_name=connector.display_name,
                    ready=connector.ready,
                    auth_action=connector.auth_action,
                    tools=tuple(
                        HarnessResolvedConnectorTool(tool.raw_name, None, {})
                        for tool in connector.tools
                    ),
                )
                for connector in catalog.connectors
            ),
        ),
        ResolvedConnectorSelection(
            selection_revision="selection",
            enable_connectors=True,
            implicit_source_enabled=True,
            connector_settings=(),
            enabled_tools=(),
            disabled_tools=(),
        ),
    )
    apps.update_routes(snapshot, catalog)


def _call(entry_id: str) -> PublicEffectEntry:
    return PublicEffectEntry(
        id=entry_id,
        session_id="session-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        title=_TOOL,
        detail=GenericEffectDetail(
            tool_name=_TOOL,
            display=EffectCallDisplay(
                summary=_TOOL, verb="Running", message=_TOOL, status_text=_TOOL
            ),
        ),
        state=RunningEffectState(),
    )


def _app_of(apps: SessionMcpApps, entry_id: str) -> McpApp | None:
    [entry] = apps.apply([_call(entry_id)])
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.detail, GenericEffectDetail)
    return entry.detail.mcp_app


def test_a_call_keeps_the_app_it_was_shown_with() -> None:
    """*Prepare*: A session whose connector tool loses, then regains, its app.
    *Do*: Show one call before each catalog change, and show every call again.
    *Assert*: Each call keeps the app it was first shown with. Clients hold a
      completed call as immutable, so a catalog change must not patch it.
    """
    # Prepare
    apps = SessionMcpApps()
    _routes(apps, _catalog("ui://charts/chart"))

    # Do
    first = _app_of(apps, "effect-1")
    _routes(apps, _catalog(None))
    second = _app_of(apps, "effect-2")
    _routes(apps, _catalog("ui://charts/chart"))

    # Assert
    assert (first, second) == (_APP, None)
    assert (_app_of(apps, "effect-1"), _app_of(apps, "effect-2")) == (_APP, None)
    assert _app_of(apps, "effect-3") == _APP


_PLUGIN_APP = PluginMcpAppReference(
    kind="plugin",
    resource_uri="ui://charts/chart",
    plugin_name="chart-kit",
    server="charts",
)


def _plugin_snapshot(meta: JsonValue) -> MCPRouteSnapshot:
    server = ResolvedMCPServerConfig(
        name="charts",
        transport="stdio",
        command="charts-mcp",
        authorization=MCPAuthorizationRef("charts", "fingerprint", "none", "rev-1"),
    )
    return build_route_snapshot(
        catalog_revision="catalog-1",
        resolved=[(server, (MCPRemoteToolDescriptor("show_chart", meta=meta),))],
        sources=(),
    )


def _plugin_source_of(server_name: str) -> McpAppPluginSource | None:
    if server_name != "charts":
        return None
    return McpAppPluginSource(plugin_name="chart-kit", plugin_root="/plugins/chart-kit")


def _app_of_tool(apps: SessionMcpApps, entry_id: str, tool: str) -> object:
    call = _call(entry_id)
    assert isinstance(call.detail, GenericEffectDetail)
    call = call.model_copy(
        update={"detail": call.detail.model_copy(update={"tool_name": tool})}
    )
    [entry] = apps.apply([call])
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.detail, GenericEffectDetail)
    return entry.detail.mcp_app


def test_a_plugin_server_call_names_the_plugin_app_that_renders_it() -> None:
    """*Prepare*: A plugin's own MCP server tool that declares an app, and a
      connector tool that declares one.
    *Do*: Publish both catalogues, then show a call to each.
    *Assert*: The plugin call names its plugin and server; the connector call
      keeps its connector app, whichever catalogue was published last.
    """
    # Prepare
    apps = SessionMcpApps()
    _routes(apps, _catalog("ui://charts/chart"))

    # Do
    apps.update_mcp_routes(
        _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}}),
        _plugin_source_of,
    )

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") == _PLUGIN_APP
    assert _app_of(apps, "effect-2") == _APP
    assert _PLUGIN_APP.model_dump(mode="json", by_alias=True) == {
        "kind": "plugin",
        "resourceUri": "ui://charts/chart",
        "pluginName": "chart-kit",
        "server": "charts",
    }


def test_a_call_shown_before_its_servers_discovery_gets_its_app_after() -> None:
    """*Prepare*: A reopened session whose MCP server is not discovered yet
      (no cached tools), so it has no routes.
    *Do*: Show an earlier call to its app tool, then once discovery lands.
    *Assert*: The call gets its app: "no app" is not kept while pending.
    """
    # Prepare
    apps = SessionMcpApps()
    pending = MCPSourceState(
        name="charts", status="unavailable", error=MCP_DISCOVERY_PENDING
    )
    discovered = _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}})

    # Do
    apps.update_mcp_routes(
        replace(discovered, groups=(), routes={}, tools=(), sources=(pending,)),
        _plugin_source_of,
    )
    before = _app_of_tool(apps, "effect-1", "mcp_charts.show_chart")
    apps.update_mcp_routes(discovered, _plugin_source_of)
    after = _app_of_tool(apps, "effect-1", "mcp_charts.show_chart")

    # Assert
    assert (before, after) == (None, _PLUGIN_APP)


@pytest.mark.parametrize(
    "meta",
    [None, {"ui": {"resourceUri": "ui://charts/chart", "visibility": ["model"]}}],
    ids=["no-ui", "model-only"],
)
def test_a_plugin_tool_without_an_app_for_its_calls_names_none(meta: JsonValue) -> None:
    # Prepare
    apps = SessionMcpApps()

    # Do
    apps.update_mcp_routes(_plugin_snapshot(meta), _plugin_source_of)

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") is None


def test_a_server_no_plugin_owns_names_no_app() -> None:
    # Prepare
    apps = SessionMcpApps()

    # Do
    apps.update_mcp_routes(
        _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}}),
        lambda _server: None,
    )

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") is None


def test_an_app_only_tool_names_no_app_for_a_call_the_model_cannot_make() -> None:
    """An app-only tool has no route, so no model call shows its app."""
    # Prepare
    apps = SessionMcpApps()

    # Do
    apps.update_mcp_routes(
        _plugin_snapshot({
            "ui": {"resourceUri": "ui://charts/chart", "visibility": ["app"]}
        }),
        _plugin_source_of,
    )

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") is None


def test_a_tool_hidden_from_its_app_names_none_even_with_a_resource() -> None:
    """The Harness reads visibility: a routed tool its app may not see shows none."""
    # Prepare
    apps = SessionMcpApps()
    snapshot = _plugin_snapshot({"ui": {"resourceUri": "ui://charts/chart"}})
    [group] = snapshot.groups
    hidden = replace(group.tools[0], app_visible=False)
    snapshot = replace(snapshot, groups=(replace(group, tools=(hidden,)),))

    # Do
    apps.update_mcp_routes(snapshot, _plugin_source_of)

    # Assert
    assert _app_of_tool(apps, "effect-1", "mcp_charts.show_chart") is None


def test_an_old_connector_reference_without_a_kind_still_reads() -> None:
    """History an older server wrote has connector apps without ``kind``."""
    detail = GenericEffectDetail.model_validate({
        "toolName": _TOOL,
        "display": {"summary": "s", "verb": "v", "message": "m", "statusText": "t"},
        "mcpApp": {
            "resourceUri": "ui://charts/chart",
            "connectorId": "charts-id",
            "connectorName": "charts",
            "connectorDisplayName": "Charts",
        },
    })

    assert detail.mcp_app == _APP
    assert _APP.model_dump(mode="json", by_alias=True)["kind"] == "connector"


def test_a_plugin_reference_without_a_kind_is_refused() -> None:
    with pytest.raises(ValueError, match="mcpApp"):
        GenericEffectDetail.model_validate({
            "toolName": _TOOL,
            "display": {"summary": "s", "verb": "v", "message": "m", "statusText": "t"},
            "mcpApp": {
                "resourceUri": "ui://charts/chart",
                "pluginName": "chart-kit",
                "server": "charts",
            },
        })


_CONNECTOR_APP = {
    "resourceUri": "ui://charts/chart",
    "connectorId": "charts-id",
    "connectorName": "charts",
    "connectorDisplayName": "Charts",
}


@pytest.mark.parametrize(
    ("mcp_app", "expected"),
    [
        pytest.param(_CONNECTOR_APP, McpAppReference, id="connector-without-kind"),
        pytest.param(
            {
                "kind": "plugin",
                "resourceUri": "ui://acme/app",
                "pluginName": "acme",
                "server": "acme-mcp",
            },
            PluginMcpAppReference,
            id="plugin",
        ),
        pytest.param(
            {"kind": "mcp_server", "resourceUri": "ui://tools/app", "server": "tools"},
            McpServerAppReference,
            id="mcp-server",
        ),
        pytest.param(_CONNECTOR_APP | {"kind": "widget"}, None, id="unknown-kind"),
    ],
)
def test_an_effect_reads_its_app_by_kind(
    mcp_app: dict[str, str], expected: type | None
) -> None:
    """An app without ``kind`` is a connector's, as older servers sent it."""
    detail = {
        "toolName": _TOOL,
        "display": {
            "summary": _TOOL,
            "verb": "Running",
            "message": _TOOL,
            "statusText": _TOOL,
        },
        "mcpApp": mcp_app,
    }

    if expected is None:
        with pytest.raises(ValidationError):
            GenericEffectDetail.model_validate(detail)
        return
    assert type(GenericEffectDetail.model_validate(detail).mcp_app) is expected
