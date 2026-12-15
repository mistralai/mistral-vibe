"""MCP servers see the Vibe distribution when a target Session connects."""

from __future__ import annotations

from importlib.metadata import version
import json
from pathlib import Path
import sys
import tomllib

import httpx2
import pytest
import tomli_w

from tests.app_server.backend_contract.conftest import connect_backend_contract_client
from tests.stubs import fake_mcp_stdio_server
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    ContextInjectParams,
    MCPReadParams,
    MCPReadResponse,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
)

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config", "target_model"),
]


@pytest.mark.asyncio
async def test_target_session_advertises_vibe_in_mcp_initialize(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    http_url = "https://mcp.example.test/mcp"
    http_client_infos: list[object] = []
    stdio_client_info = tmp_path / "stdio-client-info.jsonl"
    config_path = config_dir / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    config["mcp_servers"] = [
        {"name": "remote", "transport": "streamable-http", "url": http_url},
        {
            "name": "local",
            "transport": "stdio",
            "command": [sys.executable, fake_mcp_stdio_server.__file__],
            "env": {"FAKE_MCP_CLIENT_INFO_LOG": str(stdio_client_info)},
        },
    ]
    config_path.write_text(tomli_w.dumps(config), encoding="utf-8")

    def mcp_server(request: httpx2.Request) -> httpx2.Response:
        assert request.url == http_url and request.method == "POST"
        message = json.loads(request.content)
        if message["method"] == "initialize":
            params = message["params"]
            http_client_infos.append(params.get("clientInfo"))
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "wire-test", "version": "1"},
            }
        elif message["method"] == "notifications/initialized":
            return httpx2.Response(202)
        else:
            assert message["method"] == "tools/list"
            result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
        response = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})
        return httpx2.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=f"event: message\ndata: {response}\n\n".encode(),
        )

    monkeypatch.setattr(
        httpx2, "AsyncHTTPTransport", lambda **_: httpx2.MockTransport(mcp_server)
    )
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        start = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(tmp_path))),
            )
        )
        session_id = start.state.session.id
        # Materialize the Session without sending a model request.
        await client.request(
            "session/context/inject",
            ContextInjectParams(
                session_id=session_id,
                input=[TextContentBlock(text="MCP client identity")],
                as_message=True,
            ),
        )
        await client.request("mcp/refresh", {"sessionId": session_id})
        state = MCPReadResponse.model_validate(
            await client.request("mcp/read", MCPReadParams(session_id=session_id))
        )
    finally:
        await client.close()

    meta = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    assert json.loads(meta.read_text(encoding="utf-8"))["runtime"] == "target"
    assert {source.name: source.status for source in state.mcp.sources} == {
        "local": "enabled",
        "remote": "enabled",
    }
    expected = {"name": "mistral-vibe", "version": version("mistral-vibe")}
    assert http_client_infos == [expected] * max(1, len(http_client_infos))
    stdio_client_infos = [
        json.loads(line)
        for line in stdio_client_info.read_text(encoding="utf-8").splitlines()
    ]
    assert stdio_client_infos == [expected] * max(1, len(stdio_client_infos))
