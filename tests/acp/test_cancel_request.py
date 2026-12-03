from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
from typing import Any

from acp.agent.connection import AgentSideConnection
import pytest

from vibe.acp.agent import VibeAcpAgent
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.session import AppServerSession


async def _read_response(reader: asyncio.StreamReader, request_id: int) -> Any:
    while True:
        message = json.loads(await asyncio.wait_for(reader.readline(), timeout=10))
        if message.get("id") == request_id and "method" not in message:
            return message


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_a_cancelled_session_new_still_answers_the_session(
    tmp_path: Path, cancel_count: int
) -> None:
    harness_host = LocalHarnessHost()
    starting = asyncio.Event()
    release = asyncio.Event()

    async def gated_start(options: LocalHarnessOptions) -> AppServerSession:
        starting.set()
        await release.wait()
        return await harness_host.start(options)

    agent = VibeAcpAgent(session_starter=gated_start)
    peer_socket, agent_socket = socket.socketpair()
    peer_reader, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(
        lambda _client: agent, agent_writer, agent_reader, use_unstable_protocol=True
    )
    try:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path), "mcpServers": []},
        }
        peer_writer.write(json.dumps(request).encode() + b"\n")
        await peer_writer.drain()
        await asyncio.wait_for(starting.wait(), timeout=10)
        cancel = {
            "jsonrpc": "2.0",
            "method": "$/cancel_request",
            "params": {"requestId": 1},
        }
        for _ in range(cancel_count):
            peer_writer.write(json.dumps(cancel).encode() + b"\n")
            await peer_writer.drain()
            await asyncio.sleep(0.1)
        release.set()

        response = await _read_response(peer_reader, 1)

        assert "error" not in response
        assert response["result"]["sessionId"] in agent.sessions
    finally:
        await connection.close()
        peer_writer.close()
        await agent.close()
        await harness_host.close()


@pytest.mark.asyncio
async def test_closing_the_connection_mid_setup_starts_no_session(
    tmp_path: Path,
) -> None:
    starting = asyncio.Event()
    release = asyncio.Event()
    setup_finished = asyncio.Event()
    started: list[LocalHarnessOptions] = []

    async def gated_start(options: LocalHarnessOptions) -> AppServerSession:
        starting.set()
        try:
            await release.wait()
            started.append(options)
            raise AssertionError("setup outlived the connection")
        finally:
            await asyncio.sleep(0.05)
            setup_finished.set()

    agent = VibeAcpAgent(session_starter=gated_start)
    peer_socket, agent_socket = socket.socketpair()
    _, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(
        lambda _client: agent, agent_writer, agent_reader, use_unstable_protocol=True
    )
    try:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path), "mcpServers": []},
        }
        peer_writer.write(json.dumps(request).encode() + b"\n")
        await peer_writer.drain()
        await asyncio.wait_for(starting.wait(), timeout=10)

        closing = asyncio.ensure_future(connection.close())
        closed_promptly, _ = await asyncio.wait({closing}, timeout=1)
        setup_finished_on_close = setup_finished.is_set()
        release.set()
        await closing
        await asyncio.sleep(0.1)

        assert closed_promptly
        assert setup_finished_on_close
        assert not started
        assert not agent.sessions
    finally:
        peer_writer.close()
        await agent.close()


@pytest.mark.asyncio
async def test_a_cancelled_session_close_still_closes_the_session(
    tmp_path: Path,
) -> None:
    harness_host = LocalHarnessHost()
    agent = VibeAcpAgent(session_starter=harness_host.start)
    peer_socket, agent_socket = socket.socketpair()
    peer_reader, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(
        lambda _client: agent, agent_writer, agent_reader, use_unstable_protocol=True
    )
    stopping = asyncio.Event()
    release = asyncio.Event()

    async def slow_to_stop() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopping.set()
            await release.wait()
            raise

    try:
        new_session = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path), "mcpServers": []},
        }
        peer_writer.write(json.dumps(new_session).encode() + b"\n")
        await peer_writer.drain()
        session_id = (await _read_response(peer_reader, 1))["result"]["sessionId"]
        session = agent.sessions[session_id]
        session.spawn(slow_to_stop())
        await asyncio.sleep(0)

        close = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/close",
            "params": {"sessionId": session_id},
        }
        peer_writer.write(json.dumps(close).encode() + b"\n")
        await peer_writer.drain()
        await asyncio.wait_for(stopping.wait(), timeout=10)
        cancel = {
            "jsonrpc": "2.0",
            "method": "$/cancel_request",
            "params": {"requestId": 2},
        }
        peer_writer.write(json.dumps(cancel).encode() + b"\n")
        await peer_writer.drain()
        await asyncio.sleep(0.1)
        release.set()

        response = await _read_response(peer_reader, 2)

        assert "error" not in response
        assert session_id not in agent.sessions
    finally:
        await connection.close()
        peer_writer.close()
        await agent.close()
        await harness_host.close()
