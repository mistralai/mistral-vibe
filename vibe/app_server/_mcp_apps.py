"""MCP Apps of connector tools and MCP server tools (SEP-1865).

A tool can declare, in its `_meta.ui`, a `ui://` resource that renders its
calls, and whether the model, the app, or both may call it. The connector
catalog keeps that resource for each connector tool, and the MCP route snapshot
carries it for each tool of an MCP server the session runs, a plugin's own or
one of the user's or the project's config; a session names, on each call to
one of those routes, the app that renders it.

The app a call was shown with is recorded with the call in the session's
``tool-calls.jsonl`` (``mcp_app``, keyed by its ``tool_call_id``). A read of
the session that is not its open one (another client's connection, or after a
restart while the app server resumes a turn on its own) has no routes, and
shows each call's app from that record alone.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Final

from pydantic import JsonValue, TypeAdapter, ValidationError

from vibe.app_server._session_backend_port import ResolvedConnectorCatalog
from vibe.app_server._session_data_store import effect_tool_call_id
from vibe.app_server._tool_call_record_writes import ToolCallRecordWrites, WriteRecord
from vibe.app_server.models import (
    AnyMcpAppReference,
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
    from vibe.app_server._session_data_store import ToolCallRecord
    from vibe.app_server._target_connectors import TargetConnectorRouteSnapshot

_UI_URI_SCHEME: Final = "ui://"

MCP_APP_FIELD: Final = "mcp_app"
"""The ``tool-calls.jsonl`` field holding the app a tool call was shown with:
``{"tool_name": <the call's tool>, "app": <its app reference>}``."""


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


@cache
def _app_reference() -> TypeAdapter[McpApp]:
    # Built on first read: the catalog imports this module at startup.
    return TypeAdapter(AnyMcpAppReference)


@dataclass(frozen=True, slots=True)
class RecordedApp:
    """The app a call was shown with, and the tool it called."""

    tool_name: str
    app: McpApp


def recorded_mcp_apps(
    records: Mapping[tuple[str, str], ToolCallRecord],
) -> dict[str, RecordedApp]:
    """The app each tool call of ``records`` recorded, by call ID.

    A record this build cannot read (an app kind a newer build added) is
    skipped: its call shows no app here.
    """
    apps: dict[str, RecordedApp] = {}
    for (_session_id, tool_call_id), record in records.items():
        value = record.data.get(MCP_APP_FIELD)
        if not isinstance(value, dict):
            continue
        tool_name = value.get("tool_name")
        if not isinstance(tool_name, str):
            continue
        try:
            app = _app_reference().validate_python(value.get("app"))
        except ValidationError:
            continue
        apps[tool_call_id] = RecordedApp(tool_name, app)
    return apps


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

    An entry's app is decided once, when a session first shows the entry,
    and kept: a completed entry is immutable for clients, so a later catalog
    must not add or remove the app of a call it already showed. "No app" is
    kept only once no MCP server's discovery is pending: until then its routes,
    and the app of an earlier call to it, are still to come.

    An app is recorded (``record``) once decided, so it outlives this process:
    a call with a record of the same tool shows the recorded app, whatever the
    routes say now. A call with no record, as one an earlier build showed, is
    decided from the routes when a live session first shows it, then
    recorded: a resumed session showed earlier calls' apps that way before
    records existed (plugin owners, which must not guess, name none instead).
    A rewind that reissues an ID for the same tool keeps its app; for another
    tool, the record is ignored. No app is not recorded.
    """

    def __init__(self, *, record: WriteRecord[JsonValue] | None = None) -> None:
        self._by_route: dict[str, McpAppReference] = {}
        self._by_mcp_route: dict[str, McpApp] = {}
        self._mcp_discovery_pending = False
        self._by_entry: dict[str, McpApp | None] = {}
        # Each entry's last copy with its app, reused while the entry is the
        # same object, so an update keeps unchanged entries (``unchanged_prefix``).
        self._shown: dict[str, tuple[PublicEffectEntry, PublicEffectEntry]] = {}
        self._recorded: dict[str, RecordedApp] = {}
        self._writes = (
            None if record is None else ToolCallRecordWrites(record, what="MCP App")
        )

    def restore(self, recorded: Mapping[str, RecordedApp]) -> None:
        """Adopt the apps the session's earlier calls recorded, by call ID.

        One recorded by this process since it opened stays: it is newer.
        """
        self._recorded = {**recorded, **self._recorded}

    def update_routes(
        self,
        snapshot: ConnectorRouteSnapshot | TargetConnectorRouteSnapshot,
        catalog: ResolvedConnectorCatalog,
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
        app = (
            self._by_entry[entry.id]
            if entry.id in self._by_entry
            else self._decide(entry, entry.detail.tool_name)
        )
        if app is None:
            return entry
        shown = self._shown.get(entry.id)
        if shown is None or shown[0] is not entry:
            shown = (
                entry,
                entry.model_copy(
                    update={"detail": entry.detail.model_copy(update={"mcp_app": app})}
                ),
            )
            self._shown[entry.id] = shown
        return shown[1]

    def _decide(self, entry: PublicEffectEntry, tool_name: str) -> McpApp | None:
        call_id = effect_tool_call_id(entry)
        recorded = self._recorded.get(call_id)
        if recorded is not None and recorded.tool_name == tool_name:
            self._by_entry[entry.id] = recorded.app
            return recorded.app
        app = self._by_route.get(tool_name) or self._by_mcp_route.get(tool_name)
        if app is not None or not self._mcp_discovery_pending:
            self._by_entry[entry.id] = app
        if app is not None:
            self._recorded[call_id] = RecordedApp(tool_name, app)
            if self._writes is not None:
                self._writes.queue(
                    entry.session_id,
                    call_id,
                    {"tool_name": tool_name, "app": app.model_dump(mode="json")},
                )
        return app

    async def flush(self) -> None:
        """Write every app still to record, as the session closes or forks."""
        if self._writes is not None:
            await self._writes.flush()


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
    "MCP_APP_FIELD",
    "ConnectorToolUi",
    "McpApp",
    "RecordedApp",
    "SessionMcpApps",
    "connector_effect_tool_name",
    "connector_tool_ui",
    "mcp_app_reference",
    "mcp_app_resource_uri",
    "recorded_mcp_apps",
]
