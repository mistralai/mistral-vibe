from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import json
from pathlib import Path
import socket
from typing import Any

from acp import PROTOCOL_VERSION
from acp.agent.connection import AgentSideConnection
import pytest
import pytest_asyncio

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import (
    INVALID_PARAMS,
    InvalidRequestError,
    SessionNotFoundError,
)
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.session import AppServerSession

_UNKNOWN_ID = "0f0e0d0c-0000-4000-8000-00000000dead"

type _Call = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


@pytest_asyncio.fixture
async def call() -> AsyncIterator[_Call]:
    host = LocalHarnessHost()
    agent = VibeAcpAgent(session_starter=host.start)
    peer_socket, agent_socket = socket.socketpair()
    peer_reader, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(
        lambda _client: agent, agent_writer, agent_reader, use_unstable_protocol=True
    )
    next_id = 0

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal next_id
        next_id += 1
        message = {"jsonrpc": "2.0", "id": next_id, "method": method}
        peer_writer.write(json.dumps({**message, "params": params}).encode() + b"\n")
        await peer_writer.drain()
        while (
            response := json.loads(
                await asyncio.wait_for(peer_reader.readline(), timeout=10)
            )
        ).get("id") != next_id:
            pass
        return response

    try:
        initialized = await request("initialize", {"protocolVersion": PROTOCOL_VERSION})
        assert "result" in initialized
        yield request
    finally:
        await connection.close()
        peer_writer.close()
        await agent.close()
        await host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("session/prompt", {"prompt": [{"type": "text", "text": "hello"}]}),
        ("session/set_mode", {"modeId": "default"}),
        ("session/set_config_option", {"configId": "mode", "value": "default"}),
        ("session/load", {"cwd": str(Path.cwd()), "mcpServers": []}),
        ("session/resume", {"cwd": str(Path.cwd())}),
        ("session/fork", {"cwd": str(Path.cwd())}),
        ("_rewind/preview", {"messageId": "message-1"}),
    ],
)
async def test_a_request_for_an_unknown_session_answers_resource_not_found(
    call: _Call, method: str, params: dict[str, Any]
) -> None:
    response = await call(method, {"sessionId": _UNKNOWN_ID, **params})

    assert response["error"] == {
        "code": -32002,
        "message": f"Session not found: {_UNKNOWN_ID}",
        "data": {"sessionId": _UNKNOWN_ID},
    }


@pytest.mark.asyncio
async def test_closing_an_unknown_session_succeeds(call: _Call) -> None:
    response = await call("session/close", {"sessionId": _UNKNOWN_ID})

    assert response == {"jsonrpc": "2.0", "id": 2, "result": {}}


@pytest.mark.asyncio
async def test_closing_a_session_while_it_is_opening_is_rejected() -> None:
    host = LocalHarnessHost()
    started, release = asyncio.Event(), asyncio.Event()

    async def start_then_hold(options: LocalHarnessOptions) -> AppServerSession:
        started.set()
        await release.wait()
        return await host.start(options)

    agent = VibeAcpAgent(session_starter=start_then_hold)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    opening: asyncio.Task[Any] | None = None
    try:
        opening = asyncio.create_task(
            agent.resume_session(session_id=_UNKNOWN_ID, cwd=str(Path.cwd()))
        )
        await asyncio.wait_for(started.wait(), timeout=10)

        with pytest.raises(InvalidRequestError, match="still opening") as exc_info:
            await agent.close_session(session_id=_UNKNOWN_ID)
        assert exc_info.value.code == INVALID_PARAMS

        release.set()
        with pytest.raises(SessionNotFoundError):
            await opening
        assert await agent.close_session(session_id=_UNKNOWN_ID) is not None
    finally:
        release.set()
        if opening is not None:
            await asyncio.gather(opening, return_exceptions=True)
        await agent.close()
        await host.close()
