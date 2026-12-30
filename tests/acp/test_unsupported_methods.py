from __future__ import annotations

import asyncio
import inspect
import json
import socket
from typing import Any

from acp import Agent as AcpAgent
from acp.agent.connection import AgentSideConnection
import pytest

from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import METHOD_NOT_FOUND

_PROTOCOL_ROUTES = [
    name
    for name, member in inspect.getmembers(AcpAgent)
    if hasattr(member, "__route__")
]


@pytest.mark.parametrize("attr", _PROTOCOL_ROUTES)
def test_every_acp_route_has_a_vibe_handler(attr: str) -> None:
    assert getattr(VibeAcpAgent, attr) is not getattr(AcpAgent, attr)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("providers/list", {}),
        ("session/archive", {"sessionId": "session-1"}),
        ("session/unarchive", {"sessionId": "session-1"}),
        ("session/status", {"sessionId": "session-1"}),
        ("session/options", {"cwd": "/tmp"}),
        ("auth/status", {}),
    ],
)
async def test_unsupported_acp_requests_answer_method_not_found(
    method: str, params: dict[str, Any]
) -> None:
    peer_socket, agent_socket = socket.socketpair()
    peer_reader, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(
        lambda _client: VibeAcpAgent(),
        agent_writer,
        agent_reader,
        use_unstable_protocol=True,
    )
    try:
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        peer_writer.write(json.dumps(request).encode() + b"\n")
        await peer_writer.drain()
        line = await asyncio.wait_for(peer_reader.readline(), timeout=5)

        response = json.loads(line)
        assert "result" not in response
        assert response["error"]["code"] == METHOD_NOT_FOUND
    finally:
        await connection.close()
        peer_writer.close()
