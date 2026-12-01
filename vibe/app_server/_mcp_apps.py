"""MCP Apps of connector tools and MCP server tools (SEP-1865).

A tool can declare, in its `_meta.ui`, a `ui://` resource that renders its
calls, and whether the model, the app, or both may call it. The connector
catalog keeps that resource for each connector tool, and the MCP route snapshot
carries it for each tool of an MCP server the session runs, a plugin's own or
one of the user's or the project's config; a session names, on each call to
one of those routes, the app that renders it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from pydantic import JsonValue

from vibe.app_server._session_backend_port import ResolvedConnectorCatalog
from vibe.app_server.models import (
    GenericEffectDetail,
    McpAppReference,
    McpServerAppReference,
    PluginMcpAppReference,
    PublicEffectEntry,
    PublicHistoryEntry,
)
from vibe.app_server.protocol import McpAppPluginSource, McpAppSource

if TYPE_CHECKING:
    # The catalog imports this module at startup; the Harness loads later.
    from mistralai_vibe_local_harness.vibe import (
        ConnectorRouteSnapshot,
        MCPRouteSnapshot,
    )

_UI_URI_SCHEME: Final = "ui://"


@dataclass(frozen=True, slots=True)
class ConnectorToolUi:
    model_visible: bool
    resource_uri: str | None


def connector_tool_ui(meta: JsonValue) -> ConnectorToolUi:
    """Read a tool's `_meta` as the cloud Runtime does (`mcp_annotations.py`).

    Only for connector tools: an MCP server's tools come with their visibility
    read by the Harness (``MCPToolDescriptor.app_visible``).
    """
    from mistralai_vibe_local_harness.vibe._mcp_apps import (
        APP_AUDIENCE,
        MODEL_AUDIENCE,
        mcp_tool_visibility,
    )

    visibility = mcp_tool_visibility(meta)
    return ConnectorToolUi(
        model_visible=MODEL_AUDIENCE in visibility,
        resource_uri=mcp_app_resource_uri(meta) if APP_AUDIENCE in visibility else None,
    )


def connector_effect_tool_name(group_name: str, programmatic_name: str) -> str:
    """The tool name a connector call's effect carries (the Harness projection)."""
    return f"{group_name}.{programmatic_name}"


type McpApp = McpAppReference | PluginMcpAppReference | McpServerAppReference


def mcp_app_reference(server: str, source: McpAppSource, resource_uri: str) -> McpApp:
    """The app of ``server``'s tool rendering ``resource_uri``, as ``source`` owns it."""
    if isinstance(source, McpAppPluginSource):
        return PluginMcpAppReference(
            kind="plugin",
            resource_uri=resource_uri,
            plugin_name=source.plugin_name,
            server=server,
        )
    return McpServerAppReference(
        kind="mcp_server", resource_uri=resource_uri, server=server
    )


class SessionMcpApps:
    """The MCP App of each connector or MCP server call in one session.

    Connector and MCP server routes are published by separate catalogues, so
    each keeps its own map and a lookup reads both.

    An entry's app is decided once, when the session first shows the entry,
    and kept: a completed entry is immutable for clients, so a later catalog
    must not add or remove the app of a call it already showed. "No app" is
    kept only once no MCP server's discovery is pending: until then its routes,
    and the app of an earlier call to it, are still to come.
    """

    def __init__(self) -> None:
        self._by_route: dict[str, McpAppReference] = {}
        self._by_mcp_route: dict[str, McpApp] = {}
        self._mcp_discovery_pending = False
        self._by_entry: dict[str, McpApp | None] = {}

    def update_routes(
        self, snapshot: ConnectorRouteSnapshot, catalog: ResolvedConnectorCatalog
    ) -> None:
        uris = {
            (connector.raw_id, tool.raw_name): tool.ui_resource_uri
            for connector in catalog.connectors
            for tool in connector.tools
        }
        self._by_route = {
            connector_effect_tool_name(
                tool.group_name, tool.programmatic_name
            ): McpAppReference(
                resource_uri=uri,
                connector_id=source.raw_id,
                connector_name=source.alias,
                connector_display_name=source.display_name,
            )
            for source in snapshot.sources
            for tool in source.tools
            if (uri := uris.get((source.raw_id, tool.remote_name))) is not None
        }

    def update_mcp_routes(
        self,
        snapshot: MCPRouteSnapshot,
        source_of: Callable[[str], McpAppSource | None],
    ) -> None:
        """Name the apps of the routed tools of the session's MCP servers.

        ``source_of(server)`` is whose server it is, or None for one whose
        apps the session does not serve.
        """
        from mistralai_vibe_local_harness.vibe import MCP_DISCOVERY_PENDING

        self._mcp_discovery_pending = any(
            source.error == MCP_DISCOVERY_PENDING for source in snapshot.sources
        )
        self._by_mcp_route = {
            connector_effect_tool_name(
                tool.group_name, tool.programmatic_name
            ): mcp_app_reference(tool.server_name, source, uri)
            for group in snapshot.groups
            for tool in group.tools
            if tool.app_visible
            and (uri := mcp_app_resource_uri(tool.meta)) is not None
            and (source := source_of(tool.server_name)) is not None
        }

    def apply(self, history: Sequence[PublicHistoryEntry]) -> list[PublicHistoryEntry]:
        return [self._with_app(entry) for entry in history]

    def _with_app(self, entry: PublicHistoryEntry) -> PublicHistoryEntry:
        if not isinstance(entry, PublicEffectEntry) or not isinstance(
            entry.detail, GenericEffectDetail
        ):
            return entry
        app = self._by_entry.get(entry.id)
        if entry.id not in self._by_entry:
            tool_name = entry.detail.tool_name
            app = self._by_route.get(tool_name) or self._by_mcp_route.get(tool_name)
            if app is not None or not self._mcp_discovery_pending:
                self._by_entry[entry.id] = app
        if app is None:
            return entry
        return entry.model_copy(
            update={"detail": entry.detail.model_copy(update={"mcp_app": app})}
        )


def mcp_app_resource_uri(meta: JsonValue) -> str | None:
    """The ``ui://`` resource a tool's ``_meta.ui`` names, if a valid one."""
    if not isinstance(meta, dict):
        return None
    ui = meta.get("ui")
    uri = None
    if isinstance(ui, dict):
        uri = ui.get("resourceUri")
        if uri is None:
            uri = ui.get("resource_uri")
    if uri is None:
        uri = meta.get("ui/resourceUri")
    if not isinstance(uri, str):
        return None
    uri = uri.strip()
    if not uri.startswith(_UI_URI_SCHEME) or uri == _UI_URI_SCHEME:
        return None
    return uri


__all__ = [
    "ConnectorToolUi",
    "McpApp",
    "SessionMcpApps",
    "connector_effect_tool_name",
    "connector_tool_ui",
    "mcp_app_reference",
    "mcp_app_resource_uri",
]
