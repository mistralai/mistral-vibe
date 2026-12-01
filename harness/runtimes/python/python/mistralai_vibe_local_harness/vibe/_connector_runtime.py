"""Session-owned connector route planning and gateway execution."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Iterable
import contextlib
import logging

from mistralai_vibe_local_harness.vibe._connector_models import (
    ConnectorAuthorizationRequiredSignal,
    ConnectorGateway,
    ConnectorNormalizedResult,
    ConnectorRouteSnapshot,
    ConnectorRuntimeEventSink,
    ConnectorRuntimeFailure,
    ConnectorSnapshotAcceptor,
    ConnectorSourceState,
    JsonObject,
    ResolvedConnector,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
    empty_connector_snapshot,
)
from mistralai_vibe_local_harness.vibe._connector_naming import build_connector_snapshot
from mistralai_vibe_local_harness.vibe._tool_schemas import (
    ToolsLeftOutSignal,
    type_is_not_object,
)

logger = logging.getLogger(__name__)

# Connectors Mistral hosts behind the gateway: only they receive the session id. The
# gateway relays request `_meta` to every connector's server, third-party ones included.
_SESSION_ID_CONNECTOR_ALIASES = frozenset({"mistral_mcp"})


class ConnectorRuntime:
    def __init__(
        self,
        gateway: ConnectorGateway,
        *,
        event_sink: ConnectorRuntimeEventSink | None = None,
        claimed_groups: Iterable[str] = (),
        session_id: str | None = None,
    ) -> None:
        self._gateway = gateway
        self._session_id = session_id
        self._event_sink = event_sink
        self._claimed_groups = frozenset(claimed_groups)
        self._catalog = ResolvedConnectorCatalog(revision="", connectors=())
        self._selection = ResolvedConnectorSelection(
            selection_revision="",
            enable_connectors=False,
            implicit_source_enabled=False,
            connector_settings=(),
            enabled_tools=(),
            disabled_tools=(),
        )
        self._snapshot = empty_connector_snapshot()
        self._source_overrides: dict[str, str] = {}
        self._suspended_tools: set[tuple[str, str]] = set()
        self._noticed_left_out: dict[str, tuple[str, ...]] = {}
        self._pending_authorization: dict[
            tuple[str, str], ConnectorAuthorizationRequiredSignal
        ] = {}
        self._accept_snapshot: ConnectorSnapshotAcceptor | None = None
        self._snapshot_deferred = False
        self._lock = asyncio.Lock()
        self._closed = False
        self._catalog_loading: asyncio.Event | None = None
        self._catalog_load_timeout_s = 0.0

    @property
    def snapshot(self) -> ConnectorRouteSnapshot:
        return self._snapshot

    def _session_id_for(self, raw_connector_id: str) -> str | None:
        """The session id for a Mistral-hosted connector; None for any other."""
        if self._session_id is None:
            return None
        alias = next(
            (
                connector.alias
                for connector in self._catalog.connectors
                if connector.raw_id == raw_connector_id
            ),
            None,
        )
        return self._session_id if alias in _SESSION_ID_CONNECTOR_ALIASES else None

    @contextlib.asynccontextmanager
    async def hold_calls(self, *, timeout_s: float) -> AsyncIterator[None]:
        """Hold calls while the caller loads a new catalog.

        A call made meanwhile waits for the load, at most ``timeout_s``, then
        runs on whatever routes the load left: the new catalog's, or the old
        ones if it failed. Calls already past the wait are not held.
        """
        loading = asyncio.Event()
        self._catalog_loading = loading
        self._catalog_load_timeout_s = timeout_s
        try:
            yield
        finally:
            if self._catalog_loading is loading:
                self._catalog_loading = None
            loading.set()

    def bind_snapshot_acceptor(self, acceptor: ConnectorSnapshotAcceptor) -> None:
        self._accept_snapshot = acceptor

    async def reconfigure(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        *,
        push_to_core: bool = True,
    ) -> ConnectorRouteSnapshot:
        """Plan the catalog and store the resulting route snapshot.

        With ``push_to_core`` false the snapshot is stored but not handed to the
        capability acceptor, so the routes become dispatchable without a Core
        capability reconfigure. This lets a caller ready the routes while Core is
        mid-turn (which rejects reconfigure) and publish them once Core is idle
        via ``push_snapshot_to_core``.

        Such a reconfigure keeps what the running turn learned: a connector a
        call found needing authorization stays withdrawn, with its pending
        signal, as long as the new catalog still has it. A full reconfigure
        starts afresh.
        """
        async with self._lock:
            self._guard_open()
            _validate_configuration(catalog, selection)
            _warn_dropped_tools(catalog)
            kept = {} if push_to_core else self._authorization_overrides(catalog)
            candidate = build_connector_snapshot(
                catalog,
                selection,
                source_overrides=kept,
                claimed_groups=self._claimed_groups,
            )
            if push_to_core:
                await self._accept(candidate)
            self._catalog = catalog
            self._selection = selection
            self._source_overrides = dict(kept)
            self._suspended_tools.clear()
            self._pending_authorization = {
                key: signal
                for key, signal in self._pending_authorization.items()
                if signal.alias in kept
            }
            self._snapshot = candidate
            # Kept overrides withdraw routes Core may still offer.
            self._snapshot_deferred = bool(kept)
            left_out = self._newly_left_out(candidate)
        if self._event_sink is not None:
            for signal in left_out:
                emitted = self._event_sink(signal)
                if isinstance(emitted, Awaitable):
                    await emitted
        return candidate

    def _newly_left_out(
        self, snapshot: ConnectorRouteSnapshot
    ) -> list[ToolsLeftOutSignal]:
        """The notices for tools left out of a listing not noticed before.

        Named once per listing, not on every rebuild that keeps it.
        """
        listed = {
            source.alias: source.display_name
            for source in snapshot.sources
            if source.status != "disabled"
        }
        left_out = {
            connector.alias: tuple(
                tool.raw_name
                for tool in connector.tools
                if type_is_not_object(tool.input_schema)
            )
            for connector in self._catalog.connectors
            if connector.alias in listed
        }
        signals = [
            ToolsLeftOutSignal(listed[alias], names)
            for alias, names in left_out.items()
            if names and names != self._noticed_left_out.get(alias)
        ]
        self._noticed_left_out = left_out
        return signals

    def _authorization_overrides(
        self, catalog: ResolvedConnectorCatalog
    ) -> dict[str, str]:
        """The authorization withdrawals that still apply to ``catalog``."""
        aliases = {connector.alias for connector in catalog.connectors}
        return {
            alias: status
            for alias, status in self._source_overrides.items()
            if status == "needs_auth" and alias in aliases
        }

    async def push_snapshot_to_core(self) -> None:
        """Hand the current route snapshot to the capability acceptor.

        Pairs with a ``reconfigure(push_to_core=False)`` to publish the readied
        routes to Core once it is idle.
        """
        async with self._lock:
            self._guard_open()
            await self._accept(self._snapshot)
            self._snapshot_deferred = False

    async def publish_deferred_snapshot(self) -> None:
        """Hand Core the routes a connector call withdrew while Core was running.

        A gateway authorization rejection arrives while its provided-tool Action
        is still pending, and Core rejects a capability reconfigure until no
        Action is. The withdrawn routes apply to dispatch at once; call this
        once Core is idle so the advertised capabilities catch up.
        """
        async with self._lock:
            if self._closed or not self._snapshot_deferred:
                return
            await self._accept(self._snapshot)
            self._snapshot_deferred = False

    async def suspend(
        self, *, alias: str, tool_name: str | None
    ) -> ConnectorRouteSnapshot:
        async with self._lock:
            self._guard_open()
            self._source(alias)
            source_overrides = dict(self._source_overrides)
            suspended_tools = set(self._suspended_tools)
            if tool_name is None:
                source_overrides[alias] = "disabled"
            else:
                if not any(
                    tool.raw_name == tool_name for tool in self._connector(alias).tools
                ):
                    raise ConnectorRuntimeFailure(
                        "connector_unknown_tool",
                        "Connector tool is not in the accepted catalog",
                    )
                suspended_tools.add((alias, tool_name))
            candidate = build_connector_snapshot(
                self._catalog,
                self._selection,
                source_overrides=source_overrides,
                suspended_tools=suspended_tools,
                claimed_groups=self._claimed_groups,
            )
            await self._accept(candidate)
            self._source_overrides = source_overrides
            self._suspended_tools = suspended_tools
            self._snapshot = candidate
            self._snapshot_deferred = False
            return candidate

    async def execute(
        self, *, group_name: str, tool_name: str, arguments: JsonObject
    ) -> ConnectorNormalizedResult:
        loading = self._catalog_loading
        if loading is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    loading.wait(), timeout=self._catalog_load_timeout_s
                )
        async with self._lock:
            self._guard_open()
            snapshot = self._snapshot
            route = snapshot.routes.get((group_name, tool_name))
            if route is None:
                raise ConnectorRuntimeFailure(
                    "connector_unknown_route", "Connector tool route is not available"
                )
            if (
                route.catalog_revision != snapshot.catalog_revision
                or route.route_revision != snapshot.route_revision
            ):
                raise ConnectorRuntimeFailure(
                    "connector_stale_route", "Connector tool route is stale"
                )
        try:
            return await self._gateway.call(
                raw_connector_id=route.raw_connector_id,
                remote_tool_name=route.remote_tool_name,
                arguments=arguments,
                session_id=self._session_id_for(route.raw_connector_id),
            )
        except asyncio.CancelledError:
            raise
        except ConnectorRuntimeFailure as exc:
            if exc.code != "connector_authorization_required":
                raise
            await self._quarantine_authorization_rejection(
                group_name=group_name,
                tool_name=tool_name,
                route_revision=route.route_revision,
            )
            raise

    async def publish_pending_authorization(
        self, *, group_name: str, tool_name: str
    ) -> None:
        async with self._lock:
            signal = self._pending_authorization.pop((group_name, tool_name), None)
        if signal is None or self._event_sink is None:
            return
        emitted = self._event_sink(signal)
        if isinstance(emitted, Awaitable):
            await emitted

    def source(self, alias: str) -> ConnectorSourceState:
        return self._source(alias)

    async def aclose(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            self._pending_authorization.clear()
        await self._gateway.aclose()

    async def _quarantine_authorization_rejection(
        self, *, group_name: str, tool_name: str, route_revision: str
    ) -> None:
        async with self._lock:
            self._guard_open()
            current = self._snapshot.routes.get((group_name, tool_name))
            if current is None or current.route_revision != route_revision:
                return
            connector = next(
                item
                for item in self._catalog.connectors
                if item.raw_id == current.raw_connector_id
            )
            source_overrides = {**self._source_overrides, connector.alias: "needs_auth"}
            candidate = build_connector_snapshot(
                self._catalog,
                self._selection,
                source_overrides=source_overrides,
                suspended_tools=self._suspended_tools,
                claimed_groups=self._claimed_groups,
            )
            # Core is running the call's Action and rejects a capability
            # reconfigure, so only dispatch drops the routes here;
            # ``publish_deferred_snapshot`` hands them to Core once it is idle.
            self._source_overrides = source_overrides
            self._snapshot = candidate
            self._snapshot_deferred = True
            self._pending_authorization[(group_name, tool_name)] = (
                ConnectorAuthorizationRequiredSignal(
                    raw_connector_id=connector.raw_id,
                    alias=connector.alias,
                    accepted_catalog_revision=self._catalog.revision,
                    action=connector.auth_action,
                    reason="gateway_rejected",
                )
            )

    def _connector(self, alias: str) -> ResolvedConnector:
        for connector in self._catalog.connectors:
            if connector.alias == alias:
                return connector
        raise ConnectorRuntimeFailure(
            "connector_unknown_source", "Connector is not in the accepted catalog"
        )

    def _source(self, alias: str) -> ConnectorSourceState:
        for source in self._snapshot.sources:
            if source.alias == alias:
                return source
        raise ConnectorRuntimeFailure(
            "connector_unknown_source", "Connector is not in the accepted catalog"
        )

    def _guard_open(self) -> None:
        if self._closed:
            raise ConnectorRuntimeFailure(
                "connector_runtime_closed", "Connector Runtime is closed"
            )

    async def _accept(self, snapshot: ConnectorRouteSnapshot) -> None:
        # Callers store ``snapshot`` right after this returns, with no await in
        # between: an MCP update queued on the Runtime lock reads it as soon as
        # the lock is released, and would otherwise put back the previous one.
        if self._accept_snapshot is not None:
            # The acceptor owns DurableSessionRuntime's distinct lock, and its
            # capability transition is required to be action-free.
            await self._accept_snapshot(snapshot)


def plan_connector_snapshot(
    catalog: ResolvedConnectorCatalog,
    selection: ResolvedConnectorSelection,
    *,
    claimed_groups: frozenset[str] = frozenset(),
) -> ConnectorRouteSnapshot:
    """Build a validated candidate without making it the session's accepted snapshot."""
    _validate_configuration(catalog, selection)
    _warn_dropped_tools(catalog)
    return build_connector_snapshot(catalog, selection, claimed_groups=claimed_groups)


def _warn_dropped_tools(catalog: ResolvedConnectorCatalog) -> None:
    """Name each listed tool the snapshot leaves out for its schema."""
    for connector in catalog.connectors:
        for tool in connector.tools:
            if type_is_not_object(tool.input_schema):
                logger.warning(
                    'Connector %r, tool %r: input schema type is not "object"; tool unavailable',
                    connector.alias,
                    tool.raw_name,
                )


def _validate_configuration(
    catalog: ResolvedConnectorCatalog, selection: ResolvedConnectorSelection
) -> None:
    raw_ids: set[str] = set()
    aliases: set[str] = set()
    for connector in catalog.connectors:
        if not connector.raw_id or connector.raw_id in raw_ids:
            raise ConnectorRuntimeFailure(
                "connector_invalid_configuration",
                "Connector raw IDs must be non-empty and unique",
            )
        if not connector.alias or connector.alias in aliases:
            raise ConnectorRuntimeFailure(
                "connector_invalid_configuration",
                "Connector aliases must be non-empty and unique",
            )
        raw_ids.add(connector.raw_id)
        aliases.add(connector.alias)
        tool_names = [tool.raw_name for tool in connector.tools]
        if any(not name for name in tool_names) or len(tool_names) != len(
            set(tool_names)
        ):
            raise ConnectorRuntimeFailure(
                "connector_invalid_configuration",
                "Connector tool names must be non-empty and unique per source",
            )
    setting_aliases = [setting.alias for setting in selection.connector_settings]
    if len(setting_aliases) != len(set(setting_aliases)):
        raise ConnectorRuntimeFailure(
            "connector_invalid_configuration", "Connector settings must be unique"
        )


__all__ = ["ConnectorRuntime", "plan_connector_snapshot"]
