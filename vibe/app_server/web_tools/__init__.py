"""Web tools hosted by the Vibe app server (native ``web_search`` and local ``web_fetch``)."""

from __future__ import annotations

from vibe.app_server.web_tools._source import (
    BUILTIN_OPEN_URL_TOOL_NAME,
    BUILTIN_WEB_SEARCH_CONNECTOR_ID,
    ResolvedWebFetchSource,
    builtin_open_url_aliases,
    filter_connector_catalog_for_web_fetch,
    is_builtin_open_url_ready,
    is_builtin_web_search_connector,
    is_connector_open_url_explicitly_disabled,
    resolve_web_fetch_source,
    suppress_open_url_in_selection,
)
from vibe.app_server.web_tools._web_fetch import (
    WEB_FETCH_TOOL_DESCRIPTION,
    WEB_FETCH_TOOL_NAME,
    WebFetchError,
    resolved_web_fetch_config,
    run_web_fetch,
)
from vibe.app_server.web_tools._web_search import (
    WEB_SEARCH_INSTRUCTIONS,
    WEB_SEARCH_TOOL_NAME,
    WebSearchError,
    WebSearchExecutor,
    format_web_search_model_text,
    parse_web_search_response,
    resolved_web_search_config,
    run_web_search,
    web_search_tool_description,
)

__all__ = [
    "BUILTIN_OPEN_URL_TOOL_NAME",
    "BUILTIN_WEB_SEARCH_CONNECTOR_ID",
    "WEB_FETCH_TOOL_DESCRIPTION",
    "WEB_FETCH_TOOL_NAME",
    "WEB_SEARCH_INSTRUCTIONS",
    "WEB_SEARCH_TOOL_NAME",
    "ResolvedWebFetchSource",
    "WebFetchError",
    "WebSearchError",
    "WebSearchExecutor",
    "builtin_open_url_aliases",
    "filter_connector_catalog_for_web_fetch",
    "format_web_search_model_text",
    "is_builtin_open_url_ready",
    "is_builtin_web_search_connector",
    "is_connector_open_url_explicitly_disabled",
    "parse_web_search_response",
    "resolve_web_fetch_source",
    "resolved_web_fetch_config",
    "resolved_web_search_config",
    "run_web_fetch",
    "run_web_search",
    "suppress_open_url_in_selection",
    "web_search_tool_description",
]
