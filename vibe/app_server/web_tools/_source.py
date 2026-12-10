"""Source coexistence between local ``vibe.web_fetch`` and ``connector_web_search.open_url``."""

from __future__ import annotations

from dataclasses import replace
import hashlib
from typing import Literal

from vibe.app_server._session_backend_port import (
    ResolvedConnector,
    ResolvedConnectorCatalog,
    ResolvedConnectorSelection,
    ResolvedConnectorSetting,
)
from vibe.app_server.connector_catalog import (
    connector_tool_config_name,
    connector_tool_enabled,
)
from vibe.app_server.web_tools._web_fetch import (
    WEB_FETCH_TOOL_NAME,
    resolved_web_fetch_config,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.utils.matching import name_matches

# Builtin connector raw_id from connectors-gateway (UUIDs are used for custom connectors).
BUILTIN_WEB_SEARCH_CONNECTOR_ID = "web_search"
BUILTIN_OPEN_URL_TOOL_NAME = "open_url"

type ResolvedWebFetchSource = Literal["local", "connector", "off"]


def is_builtin_web_search_connector(connector: ResolvedConnector) -> bool:
    """Identify the Mistral builtin ``web_search`` connector.

    Matches either the canonical builtin ref ``raw_id == "web_search"`` or a
    UUID-backed builtin connector with ``is_builtin=True`` and alias ``"web_search"``.
    Never matches a non-builtin custom connector whose name normalizes to ``"web_search"``.
    """
    if connector.raw_id == BUILTIN_WEB_SEARCH_CONNECTOR_ID:
        return True
    return connector.is_builtin and connector.alias == BUILTIN_WEB_SEARCH_CONNECTOR_ID


def is_connector_open_url_explicitly_disabled(
    config: VibeConfigSchema, catalog: ResolvedConnectorCatalog | None
) -> bool:
    """Whether config explicitly disabled the builtin ``web_search`` connector's ``open_url``."""
    aliases = {BUILTIN_WEB_SEARCH_CONNECTOR_ID}
    if catalog is not None:
        for connector in catalog.connectors:
            if is_builtin_web_search_connector(connector):
                aliases.add(connector.alias)

    if config.disabled_tools:
        patterns = list(config.disabled_tools)
        for alias in aliases:
            if name_matches(
                connector_tool_config_name(alias, BUILTIN_OPEN_URL_TOOL_NAME), patterns
            ):
                return True

    for entry in config.connectors:
        if entry.name in aliases and (
            entry.disabled or BUILTIN_OPEN_URL_TOOL_NAME in entry.disabled_tools
        ):
            return True

    return False


def is_builtin_open_url_ready(
    catalog: ResolvedConnectorCatalog | None,
    selection: ResolvedConnectorSelection | None,
) -> bool:
    """Whether builtin ``web_search.open_url`` is connected, ready, and enabled."""
    if catalog is None or selection is None:
        return False
    for connector in catalog.connectors:
        if not is_builtin_web_search_connector(connector):
            continue
        if not connector.ready:
            return False
        if not any(
            tool.raw_name == BUILTIN_OPEN_URL_TOOL_NAME for tool in connector.tools
        ):
            return False
        return connector_tool_enabled(
            selection, alias=connector.alias, raw_tool_name=BUILTIN_OPEN_URL_TOOL_NAME
        )
    return False


def resolve_web_fetch_source(
    config: VibeConfigSchema,
    catalog: ResolvedConnectorCatalog | None,
    selection: ResolvedConnectorSelection | None,
) -> ResolvedWebFetchSource:
    """Resolve which web fetch source a session exposes (never both).

    - ``off``: expose neither local ``vibe.web_fetch`` nor ``connector_web_search.open_url``.
    - ``connector``: expose ``connector_web_search.open_url`` only if ready & enabled.
    - ``local``: expose local ``vibe.web_fetch`` and suppress builtin ``open_url``.
    - ``auto``: expose ``connector_web_search.open_url`` if ready & enabled;
      otherwise expose local ``vibe.web_fetch`` UNLESS ``connector_web_search_open_url``
      was explicitly disabled in config (in which case expose neither).
    """
    wf_config = resolved_web_fetch_config(config.tools.get(WEB_FETCH_TOOL_NAME))
    match wf_config.source:
        case "off":
            return "off"
        case "local":
            return "local"
        case "connector":
            return "connector"
        case "auto":
            if is_connector_open_url_explicitly_disabled(config, catalog):
                return "off"
            if is_builtin_open_url_ready(catalog, selection):
                return "connector"
            return "local"


def builtin_open_url_aliases(
    catalog: ResolvedConnectorCatalog | None,
) -> frozenset[str]:
    """Return the connector aliases of builtin ``web_search`` connectors in *catalog*."""
    if catalog is None:
        return frozenset()
    return frozenset(
        connector.alias
        for connector in catalog.connectors
        if is_builtin_web_search_connector(connector)
    )


def suppress_open_url_in_selection(
    catalog: ResolvedConnectorCatalog, selection: ResolvedConnectorSelection
) -> ResolvedConnectorSelection:
    """Return a copy of *selection* disabling builtin ``web_search.open_url``."""
    aliases = builtin_open_url_aliases(catalog)
    if not aliases:
        return selection
    by_alias = {item.alias: item for item in selection.connector_settings}
    changed = False
    for alias in aliases:
        existing = by_alias.get(alias)
        if existing is None:
            by_alias[alias] = ResolvedConnectorSetting(
                alias=alias,
                disabled=False,
                disabled_tools=frozenset({BUILTIN_OPEN_URL_TOOL_NAME}),
            )
            changed = True
        elif BUILTIN_OPEN_URL_TOOL_NAME not in existing.disabled_tools:
            by_alias[alias] = replace(
                existing,
                disabled_tools=existing.disabled_tools | {BUILTIN_OPEN_URL_TOOL_NAME},
            )
            changed = True
    if not changed:
        return selection
    revision = hashlib.sha256(
        f"{selection.selection_revision}:no_builtin_open_url".encode()
    ).hexdigest()
    return replace(
        selection,
        selection_revision=revision,
        connector_settings=tuple(by_alias.values()),
    )


def filter_connector_catalog_for_web_fetch(
    catalog: ResolvedConnectorCatalog, *, resolved_source: ResolvedWebFetchSource
) -> ResolvedConnectorCatalog:
    """Strip ``open_url`` from the builtin ``web_search`` connector when local or off."""
    if resolved_source == "connector":
        return catalog
    changed = False
    connectors: list[ResolvedConnector] = []
    for connector in catalog.connectors:
        if is_builtin_web_search_connector(connector):
            filtered_tools = tuple(
                tool
                for tool in connector.tools
                if tool.raw_name != BUILTIN_OPEN_URL_TOOL_NAME
            )
            if len(filtered_tools) != len(connector.tools):
                changed = True
                connector = replace(connector, tools=filtered_tools)
        connectors.append(connector)
    if not changed:
        return catalog
    revision = hashlib.sha256(
        f"{catalog.revision}:no_builtin_open_url".encode()
    ).hexdigest()
    return replace(catalog, revision=revision, connectors=tuple(connectors))


__all__ = [
    "BUILTIN_OPEN_URL_TOOL_NAME",
    "BUILTIN_WEB_SEARCH_CONNECTOR_ID",
    "ResolvedWebFetchSource",
    "builtin_open_url_aliases",
    "filter_connector_catalog_for_web_fetch",
    "is_builtin_open_url_ready",
    "is_builtin_web_search_connector",
    "is_connector_open_url_explicitly_disabled",
    "resolve_web_fetch_source",
    "suppress_open_url_in_selection",
]
