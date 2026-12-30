from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
import tomllib
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import PROTOCOL_VERSION
from acp.agent.connection import AgentSideConnection
from acp.schema import DeleteSessionResponse
import pytest
import tomli_w

from tests.acp.conftest import _create_acp_agent
from tests.stubs.historical_session import write_historical_session
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.commands.registry import AcpCommandRegistry
from vibe.acp.exceptions import SESSION_OPEN_ELSEWHERE, SessionOpenElsewhereError
from vibe.acp.session import AcpSession
from vibe.app_server.host import AppServerHost
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from vibe.app_server.session import AppServerSession
from vibe.core.config import VibeConfigSchema
from vibe.core.types import LLMMessage, Role

_SAVED_ID = "0f0e0d0c-0000-4000-8000-000000000001"


@pytest.fixture
def saved_session(config_dir: Path, tmp_path: Path) -> Path:
    config_file = config_dir / "config.toml"
    raw = tomllib.loads(config_file.read_text(encoding="utf-8"))
    raw["session_logging"] = {"enabled": True, "save_dir": str(tmp_path / "logs")}
    config_file.write_text(tomli_w.dumps(raw), encoding="utf-8")
    return write_historical_session(
        config=VibeConfigSchema.model_validate(raw),
        session_id=_SAVED_ID,
        messages=[LLMMessage(role=Role.user, content="hello")],
    )


def _live_session(agent: VibeAcpAgent, saved_session_id: str) -> AcpSession:
    app_server = MagicMock(spec=AppServerSession)
    app_server.session_id = saved_session_id
    app_server.exit_summary.return_value.session_id = saved_session_id
    app_server.close = AsyncMock()
    session = AcpSession(
        session_id="live-session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )
    agent.sessions[session.id] = session
    return session


@pytest.mark.asyncio
async def test_initialize_advertises_session_delete() -> None:
    agent = _create_acp_agent()
    try:
        response = await agent.initialize(protocol_version=PROTOCOL_VERSION)
    finally:
        await agent.close()

    wire = response.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert wire["agentCapabilities"]["sessionCapabilities"]["delete"] == {}


@pytest.mark.asyncio
async def test_delete_session_closes_a_live_session_and_removes_its_saved_session(
    saved_session: Path,
) -> None:
    agent = _create_acp_agent()
    live = _live_session(agent, _SAVED_ID)
    try:
        response = await agent.delete_session(live.id)
    finally:
        await agent.close()

    assert isinstance(response, DeleteSessionResponse)
    assert live.id not in agent.sessions
    cast(AsyncMock, live.app_server.close).assert_awaited_once()
    assert not saved_session.exists()


@pytest.mark.asyncio
async def test_delete_session_closes_a_live_session_that_was_never_saved() -> None:
    agent = _create_acp_agent()
    live = _live_session(agent, "never-saved")
    try:
        response = await agent.delete_session(live.id)
    finally:
        await agent.close()

    assert isinstance(response, DeleteSessionResponse)
    assert live.id not in agent.sessions
    cast(AsyncMock, live.app_server.close).assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_session_removes_a_saved_session_that_is_not_live(
    saved_session: Path,
) -> None:
    agent = _create_acp_agent()
    try:
        response = await agent.delete_session(_SAVED_ID)
    finally:
        await agent.close()

    assert isinstance(response, DeleteSessionResponse)
    assert not saved_session.exists()


@pytest.mark.asyncio
async def test_delete_session_of_an_unknown_session_succeeds_silently(
    saved_session: Path,
) -> None:
    agent = _create_acp_agent()
    try:
        response = await agent.delete_session("never-existed")
    finally:
        await agent.close()

    assert isinstance(response, DeleteSessionResponse)
    assert saved_session.exists()


def _agent_whose_delete_fails(error: ProtocolError) -> VibeAcpAgent:
    agent = _create_acp_agent()
    host = MagicMock(spec=AppServerHost)
    host.delete_session = AsyncMock(side_effect=AppServerResponseError(error))
    host.close = AsyncMock()
    cast(Any, agent)._passive_host = host
    return agent


@pytest.mark.asyncio
async def test_delete_session_open_in_another_process_answers_open_elsewhere(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent = _agent_whose_delete_fails(
        ProtocolError(
            code=ProtocolErrorCode.CONFLICT,
            message=f"Session is already open: {_SAVED_ID}",
            data={"harnessCode": "session_busy"},
        )
    )
    try:
        with pytest.raises(SessionOpenElsewhereError) as raised:
            await agent.delete_session(_SAVED_ID)
    finally:
        await agent.close()

    assert raised.value.code == SESSION_OPEN_ELSEWHERE
    assert sentry_events == []


@pytest.mark.asyncio
async def test_delete_session_failing_on_a_full_disk_is_not_reported(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent = _agent_whose_delete_fails(
        ProtocolError(
            code=ProtocolErrorCode.INTERNAL_ERROR,
            message="[Errno 28] No space left on device",
            data={"exceptionType": "OSError"},
        )
    )
    try:
        with pytest.raises(AppServerResponseError):
            await agent.delete_session(_SAVED_ID)
    finally:
        await agent.close()

    assert sentry_events == []


@pytest.mark.asyncio
async def test_session_delete_extension_still_removes_a_saved_session(
    saved_session: Path,
) -> None:
    agent = _create_acp_agent()
    try:
        result = await agent.ext_method("session/delete", {"sessionId": _SAVED_ID})
    finally:
        await agent.close()

    assert result == {}
    assert not saved_session.exists()


@pytest.mark.asyncio
async def test_session_delete_extension_of_an_unknown_session_succeeds_silently(
    saved_session: Path, sentry_events: list[dict[str, Any]]
) -> None:
    agent = _create_acp_agent()
    try:
        result = await agent.ext_method(
            "session/delete", {"sessionId": "never-existed"}
        )
    finally:
        await agent.close()

    assert result == {}
    assert saved_session.exists()
    assert sentry_events == []


@pytest.mark.asyncio
async def test_session_delete_request_on_the_wire_removes_a_saved_session(
    saved_session: Path,
) -> None:
    agent = VibeAcpAgent()
    peer_socket, agent_socket = socket.socketpair()
    peer_reader, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(lambda _client: agent, agent_writer, agent_reader)
    try:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/delete",
            "params": {"sessionId": _SAVED_ID},
        }
        peer_writer.write(json.dumps(request).encode() + b"\n")
        await peer_writer.drain()
        line = await asyncio.wait_for(peer_reader.readline(), timeout=10)
    finally:
        await connection.close()
        await agent.close()
        peer_writer.close()

    assert json.loads(line) == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert not saved_session.exists()
