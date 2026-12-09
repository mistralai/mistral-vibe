from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPRemoteToolDescriptor,
    ResolvedMCPServerConfig,
)
from mistralai_vibe_local_harness.vibe._mcp_naming import build_route_snapshot
from vibe.app_server.mcp_catalog import _published_tool_name


@pytest.mark.parametrize(
    ("server", "tool"),
    [
        ("github", "search"),
        ("GitHub", "Search"),
        ("my-server", "search"),
        ("1x", "search"),
        ("docs", "créer"),
        ("docs", "a.b"),
    ],
)
@pytest.mark.asyncio
async def test_a_sessionless_toggle_judges_the_harness_display_name(
    server: str, tool: str
) -> None:
    snapshot = build_route_snapshot(
        catalog_revision="",
        resolved=[
            (
                ResolvedMCPServerConfig(name=server, transport="stdio"),
                (MCPRemoteToolDescriptor(remote_name=tool),),
            )
        ],
        sources=(),
    )

    name = await _published_tool_name(
        cast(Any, SimpleNamespace(control=None)), server, tool
    )

    assert name == snapshot.tools[0].display_name
