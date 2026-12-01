"""A session's model and Plugins page call MCP Apps unsupported only where they are.

Vibe Desktop declares ``capabilities.mcpServerApps`` (DSK-2287): its sessions'
model reads the plugin's note without MCP Apps, and its Plugins page, asked on
the session's own connection, does not list them. A client that does not (the
CLI) keeps both.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from tests.app_server.test_plugin_mcp_apps_supported import (
    mount_board_plugin,
    parts_on_every_answer,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server.protocol import ClientCapabilities, SessionOptions


@pytest.mark.asyncio
@pytest.mark.both_paths
@pytest.mark.parametrize("renders_mcp_apps", [True, False])
async def test_a_sessions_model_and_plugins_page_follow_the_clients_capability(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    tmp_path: Path,
    renders_mcp_apps: bool,
) -> None:
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Done")
    )
    builtins = tmp_path / "builtins"
    mount_board_plugin(builtins / "board")
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(mcp_server_apps=renders_mcp_apps),
        process_services=process_services,
        process=HarnessProcess(
            services=process_services, additional_builtin_plugin_roots=[builtins]
        ),
    )

    # Do
    try:
        session = await connection.host.open_session()
        try:
            _ = [event async for event in session.act("hi")]
            # The Plugins page, asked on the connection the session is attached to.
            parts = await parts_on_every_answer(connection.client)
        finally:
            await session.close()
    finally:
        await connection.host.close()

    # Assert: what the model read of the plugin.
    prompt = json.dumps(
        json.loads(backend_contract_mistral_api.calls[-1].request.content)["messages"]
    )
    assert "its Views (`board`)" in prompt
    assert ("MCP Apps" in prompt) is not renders_mcp_apps
    expected = ["view"] if renders_mcp_apps else ["view", "mcp_app"]
    assert parts == [expected] * 3
