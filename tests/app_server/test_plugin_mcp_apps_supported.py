"""A plugin's MCP Apps are supported where the client renders them (DSK-2287).

Vibe Desktop declares ``capabilities.mcpServerApps``: its Plugins page no longer
calls the MCP Apps unsupported. The CLI declares nothing and keeps the mark.
The model's note: ``backend_contract/test_plugin_mcp_apps_note.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from pathlib import Path

import pytest

from vibe.app_server._connection_protocol import ClientCapabilities, ClientInfo
from vibe.app_server._model import validate_wire
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    PluginsLocalDetailsResponse,
    PluginsLocalListResponse,
    PluginsLocalSetEnabledResponse,
)
from vibe.app_server.transport import memory_transport_pair


def mount_board_plugin(root: Path) -> None:
    """A plugin with a View and a tool whose UI is an MCP App."""
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "board",
            "version": "1.0.0",
            "description": "A board.",
        })
    )
    vibe = root / "ai.mistral.vibe"
    (vibe / "views" / "board").mkdir(parents=True)
    (vibe / "views" / "board" / "view.json").write_text(
        json.dumps({"schemaVersion": 1, "name": "board", "description": "d"})
    )
    # A server counts only when mcp.json declares it, as le-chat reads it.
    (root / "mcp.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers": {
                "main": {"type": "stdio", "command": "node", "args": ["server.js"]}
            },
        })
    )
    (vibe / "mcp-manifest.json").write_text(
        json.dumps({
            "schemaVersion": 1,
            "servers": {
                "main": {
                    "tools": [
                        {
                            "name": "edit",
                            "inputSchema": {},
                            "_meta": {"ui": {"resourceUri": "ui://board/editor"}},
                        }
                    ]
                }
            },
        })
    )


@asynccontextmanager
async def _client(
    process_services: ProcessServices, capabilities: ClientCapabilities
) -> AsyncIterator[AppServerClient]:
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    await client.initialize(
        ClientInfo(name="test", version="1", entrypoint="desktop"), capabilities
    )
    await client.notify("initialized")
    try:
        yield client
    finally:
        await client.close()


async def parts_on_every_answer(client: AppServerClient) -> list[list[str]]:
    listed = validate_wire(
        PluginsLocalListResponse, await client.request("plugins/local/list", {})
    )
    details = validate_wire(
        PluginsLocalDetailsResponse,
        await client.request("plugins/local/details", {"name": "board"}),
    )
    toggled = validate_wire(
        PluginsLocalSetEnabledResponse,
        await client.request(
            "plugins/local/setEnabled", {"name": "board", "enabled": True}
        ),
    )
    [row] = [plugin for plugin in listed.plugins if plugin.name == "board"]
    assert details.contents is not None
    return [
        list(row.unsupported_parts),
        list(details.contents.unsupported_parts),
        list(toggled.plugin.unsupported_parts),
    ]


@pytest.mark.asyncio
async def test_a_client_that_renders_mcp_apps_is_not_told_they_are_unsupported(
    config_dir: Path, process_services: ProcessServices
) -> None:
    mount_board_plugin(config_dir / "plugins" / "board")

    async with _client(
        process_services, ClientCapabilities(mcp_server_apps=True)
    ) as desktop:
        parts = await parts_on_every_answer(desktop)

    # The row, the page and a toggle's answer: the View is still unsupported.
    assert parts == [["view"], ["view"], ["view"]]


@pytest.mark.asyncio
async def test_a_client_that_does_not_render_them_still_is(
    config_dir: Path, process_services: ProcessServices
) -> None:
    mount_board_plugin(config_dir / "plugins" / "board")

    async with _client(process_services, ClientCapabilities()) as cli:
        parts = await parts_on_every_answer(cli)

    assert parts == [["view", "mcp_app"]] * 3
