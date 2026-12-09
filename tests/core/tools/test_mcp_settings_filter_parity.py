from __future__ import annotations

from typing import Any

import pytest

from mistralai_vibe_local_harness.vibe._connector_models import (
    ResolvedConnectorSelection,
)
from mistralai_vibe_local_harness.vibe._connector_naming import (
    connector_tool_enabled as harness_connector_tool_enabled,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPRemoteToolDescriptor,
    MCPToolDescriptor,
    MCPToolFilter,
    ResolvedMCPServerConfig,
)
from mistralai_vibe_local_harness.vibe._mcp_naming import build_route_snapshot
from tests.conftest import ConfigBuilder, OrchestratorLoader
from vibe.core.config import MCPStdio, VibeConfigSchema
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.tools.mcp_settings import persist_mcp_toggle

_MCP_TOOLS = [
    ("github", "search"),
    ("GitHub", "Search"),
    ("my-server", "search"),
    ("1x", "search"),
    ("docs", "créer"),
    ("docs", "a.b"),
]
_CONNECTOR_ALIASES = ["github", "GitHub", "my-server"]
_GLOBAL_FILTERS = [
    ([], []),
    (["github_*"], []),
    (["GITHUB_*"], []),
    (["re:github_.*"], []),
    (["re:GitHub_S.*"], []),
    (["re:broken("], []),
    ([""], []),
    ([" ", "*_search"], []),
    (["_1x_*", "docs_*"], []),
    (["connector_github_*"], []),
    ([], ["github_*"]),
    ([], ["re:.*SEARCH"]),
    ([], ["re:broken("]),
    ([], [""]),
    ([], ["connector_my-server_*"]),
    (["*"], ["my_server_*", "docs_cr_er"]),
]


def _harness_mcp_tool(
    server: str, tool: str, tool_filter: MCPToolFilter | None = None
) -> MCPToolDescriptor:
    snapshot = build_route_snapshot(
        catalog_revision="",
        resolved=[
            (
                ResolvedMCPServerConfig(name=server, transport="stdio"),
                (MCPRemoteToolDescriptor(remote_name=tool),),
            )
        ],
        sources=(),
        tool_filter=tool_filter,
    )
    return snapshot.tools[0]


async def _enable_refused(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], **kwargs: Any
) -> bool:
    try:
        await persist_mcp_toggle(orchestrator, disabled=False, **kwargs)
    except ValueError:
        return True
    return False


@pytest.mark.parametrize(("enabled_tools", "disabled_tools"), _GLOBAL_FILTERS)
@pytest.mark.parametrize(("server", "tool"), _MCP_TOOLS)
@pytest.mark.asyncio
async def test_an_mcp_enable_is_refused_exactly_when_the_harness_filter_hides_the_tool(
    server: str,
    tool: str,
    enabled_tools: list[str],
    disabled_tools: list[str],
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    config = build_config(
        enabled_tools=enabled_tools,
        disabled_tools=disabled_tools,
        mcp_servers=[MCPStdio(name=server, transport="stdio", command="python")],
    )
    orchestrator = load_orchestrator(config)
    # The harness reads the validated globs, as the session runtime passes them.
    tool_filter = MCPToolFilter(
        tuple(config.enabled_tools), tuple(config.disabled_tools)
    )

    refused = await _enable_refused(
        orchestrator,
        name=server,
        is_connector=False,
        tool_name=tool,
        published_name=_harness_mcp_tool(server, tool).display_name,
    )

    assert refused == (not _harness_mcp_tool(server, tool, tool_filter).enabled)


@pytest.mark.parametrize(("enabled_tools", "disabled_tools"), _GLOBAL_FILTERS)
@pytest.mark.parametrize("alias", _CONNECTOR_ALIASES)
@pytest.mark.asyncio
async def test_a_connector_enable_is_refused_exactly_when_the_harness_filter_hides_the_tool(
    alias: str,
    enabled_tools: list[str],
    disabled_tools: list[str],
    build_config: ConfigBuilder,
    load_orchestrator: OrchestratorLoader[VibeConfigSchema],
) -> None:
    config = build_config(enabled_tools=enabled_tools, disabled_tools=disabled_tools)
    orchestrator = load_orchestrator(config)
    selection = ResolvedConnectorSelection(
        selection_revision="",
        enable_connectors=True,
        implicit_source_enabled=True,
        connector_settings=(),
        enabled_tools=tuple(config.enabled_tools),
        disabled_tools=tuple(config.disabled_tools),
    )

    refused = await _enable_refused(
        orchestrator,
        name=alias,
        is_connector=True,
        tool_name="search",
        published_name=f"connector_{alias}_search",
    )

    assert refused == (
        not harness_connector_tool_enabled(
            selection, alias=alias, raw_tool_name="search"
        )
    )
