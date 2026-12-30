from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
import tomllib
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import PROTOCOL_VERSION, RequestError
from acp.agent.connection import AgentSideConnection
from acp.schema import SessionInfoUpdate, SetSessionTitleResponse
import pytest
import tomli_w

from tests.acp.conftest import _create_acp_agent
from tests.stubs.fake_client import FakeClient
from tests.stubs.historical_session import write_historical_session
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.commands.registry import AcpCommandRegistry
from vibe.acp.exceptions import (
    INVALID_PARAMS,
    SESSION_OPEN_ELSEWHERE,
    InvalidRequestError,
    SessionOpenElsewhereError,
)
from vibe.acp.session import AcpSession
from vibe.app_server.events import SessionUpdated
from vibe.app_server.host import AppServerHost
from vibe.app_server.local import LocalHarnessHost
from vibe.app_server.models import IdleSessionStatus, PublicSession
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
    SessionTitleUpdateResponse,
)
from vibe.app_server.session import AppServerSession
from vibe.core.config import VibeConfigSchema
from vibe.core.types import LLMMessage, Role

_SAVED_ID = "0f0e0d0c-0000-4000-8000-000000000099"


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


def _titles(client: FakeClient) -> list[tuple[str, str | None]]:
    return [
        (note.session_id, note.update.title)
        for note in client._session_updates
        if isinstance(note.update, SessionInfoUpdate)
    ]


@pytest.mark.asyncio
async def test_initialize_advertises_session_title() -> None:
    agent = _create_acp_agent()
    try:
        response = await agent.initialize(protocol_version=PROTOCOL_VERSION)
    finally:
        await agent.close()

    wire = response.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert wire["agentCapabilities"]["sessionCapabilities"]["title"] == {}


@pytest.mark.asyncio
async def test_set_session_title_renames_an_open_session(tmp_path: Path) -> None:
    host = LocalHarnessHost()
    agent = _create_acp_agent(host.start)
    client = cast(FakeClient, agent.client)
    event_forwarded = asyncio.Event()
    original_forward = agent._forward_event

    async def forward_and_signal(
        session: AcpSession, event: Any, *, omit_user_message_id: str | None = None
    ) -> None:
        await original_forward(
            session, event, omit_user_message_id=omit_user_message_id
        )
        if isinstance(event, SessionUpdated) and event.session.title == "Open":
            event_forwarded.set()

    agent._forward_event = forward_and_signal  # type: ignore[method-assign]
    try:
        created = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        client._session_updates.clear()

        response = await agent.set_session_title(created.session_id, "  Open  ")
        await asyncio.wait_for(event_forwarded.wait(), timeout=5)
    finally:
        await agent.close()
        await host.close()

    assert response == SetSessionTitleResponse(title="Open")
    info_updates = [
        note.update
        for note in client._session_updates
        if isinstance(note.update, SessionInfoUpdate)
    ]
    assert len(info_updates) == 1
    assert info_updates[0].title == "Open"
    assert info_updates[0].updated_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("event_first", [True, False])
@pytest.mark.parametrize("reply_updated_at", ["1970-01-01T00:00:00.002000+00:00", None])
async def test_set_session_title_announces_a_live_rename_once(
    event_first: bool, reply_updated_at: str | None
) -> None:
    agent = _create_acp_agent()
    client = cast(FakeClient, agent.client)
    app_server = MagicMock(spec=AppServerSession)
    app_server.session_id = "open"
    app_server.close = AsyncMock()
    session = AcpSession(
        session_id="open",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )
    agent.sessions[session.id] = session
    before = PublicSession(
        id="open",
        cwd=str(Path.cwd()),
        created_at=1,
        updated_at=1,
        status=IdleSessionStatus(),
        title="Old",
    )

    after = before.model_copy(update={"title": "New", "updated_at": 2})
    event = SessionUpdated(previous=before, session=after, patch=[])

    async def rename(title: str) -> SessionTitleUpdateResponse:
        if event_first:
            await agent._forward_event(session, event)
        return SessionTitleUpdateResponse(title=title, updated_at=reply_updated_at)

    app_server.resources = MagicMock()
    app_server.resources.sessions.rename_with_metadata = AsyncMock(side_effect=rename)
    try:
        response = await agent.set_session_title("open", "New")
        if not event_first:
            await agent._forward_event(session, event)
    finally:
        await agent.close()

    assert response == SetSessionTitleResponse(title="New")
    updates = [
        (note.update.title, note.update.updated_at)
        for note in client._session_updates
        if isinstance(note.update, SessionInfoUpdate)
    ]
    expected_ts = (
        "1970-01-01T00:00:00.002000+00:00" if event_first else reply_updated_at
    )
    assert updates == [("New", expected_ts)]


@pytest.mark.asyncio
async def test_an_older_rename_reply_does_not_overwrite_a_newer_title() -> None:
    agent = _create_acp_agent()
    client = cast(FakeClient, agent.client)
    app_server = MagicMock(spec=AppServerSession)
    app_server.session_id = "open"
    app_server.close = AsyncMock()
    session = AcpSession(
        session_id="open",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )
    agent.sessions[session.id] = session
    before = PublicSession(
        id="open",
        cwd=str(Path.cwd()),
        created_at=1,
        updated_at=1,
        status=IdleSessionStatus(),
        title="Old",
    )
    newer = before.model_copy(update={"title": "Second", "updated_at": 3})

    async def rename(title: str) -> SessionTitleUpdateResponse:
        # A newer rename's event lands before this older reply returns.
        await agent._forward_event(
            session, SessionUpdated(previous=before, session=newer, patch=[])
        )
        return SessionTitleUpdateResponse(
            title=title, updated_at="1970-01-01T00:00:00.002000+00:00"
        )

    app_server.resources = MagicMock()
    app_server.resources.sessions.rename_with_metadata = AsyncMock(side_effect=rename)
    try:
        await agent.set_session_title("open", "First")
    finally:
        await agent.close()

    assert _titles(client) == [("open", "Second")]


@pytest.mark.asyncio
async def test_a_cleared_title_reaches_the_client_before_any_other_title() -> None:
    agent = _create_acp_agent()
    client = cast(FakeClient, agent.client)
    app_server = MagicMock(spec=AppServerSession)
    app_server.session_id = "open"
    app_server.close = AsyncMock()
    session = AcpSession(
        session_id="open",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )
    agent.sessions[session.id] = session
    # A loaded session's replayed preview was its only title so far.
    before = PublicSession(
        id="open",
        cwd=str(Path.cwd()),
        created_at=1,
        updated_at=1,
        status=IdleSessionStatus(),
        preview="hello",
    )
    after = before.model_copy(update={"preview": "", "updated_at": 2})
    try:
        await agent._forward_event(
            session, SessionUpdated(previous=before, session=after, patch=[])
        )
    finally:
        await agent.close()

    assert _titles(client) == [("open", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "result"),
    [("session/set_title", {"title": "Closed"}), ("_session/set_title", {})],
)
async def test_set_title_renames_a_closed_session_on_the_wire(
    saved_session: Path, method: str, result: dict[str, str]
) -> None:
    agent = VibeAcpAgent()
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
            "method": method,
            "params": {"sessionId": _SAVED_ID, "title": "  Closed  "},
        }
        peer_writer.write(json.dumps(request).encode() + b"\n")
        await peer_writer.drain()
        update, reply = [
            json.loads(await asyncio.wait_for(peer_reader.readline(), timeout=10))
            for _ in range(2)
        ]
    finally:
        await connection.close()
        await agent.close()
        peer_writer.close()

    assert update["method"] == "session/update"
    assert update["params"]["sessionId"] == _SAVED_ID
    assert update["params"]["update"] == {
        "sessionUpdate": "session_info_update",
        "title": "Closed",
    }
    assert reply == {"jsonrpc": "2.0", "id": 1, "result": result}
    assert json.loads((saved_session / "meta.json").read_text())["title"] == "Closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["", " \t\n"])
@pytest.mark.usefixtures("saved_session")
async def test_set_session_title_rejects_a_blank_title(title: str) -> None:
    agent = _create_acp_agent()
    try:
        with pytest.raises(InvalidRequestError) as raised:
            await agent.set_session_title(_SAVED_ID, title)
    finally:
        await agent.close()

    assert raised.value.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_set_session_title_of_an_unknown_session_is_not_found() -> None:
    agent = _create_acp_agent()
    try:
        with pytest.raises(RequestError) as raised:
            await agent.set_session_title("never-existed", "Title")
    finally:
        await agent.close()

    assert raised.value.code == -32002
    assert raised.value.data == {"sessionId": "never-existed"}


@pytest.mark.asyncio
async def test_set_session_title_of_a_session_open_elsewhere_names_its_pid(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent = _create_acp_agent()
    host = MagicMock(spec=AppServerHost)
    host.rename_session = AsyncMock(
        side_effect=AppServerResponseError(
            ProtocolError(
                code=ProtocolErrorCode.CONFLICT,
                message=f"Session is already open: {_SAVED_ID}",
                data={"harnessCode": "session_busy", "details": {"process_id": 4812}},
            )
        )
    )
    host.close = AsyncMock()
    cast(Any, agent)._passive_host = host
    try:
        with pytest.raises(SessionOpenElsewhereError) as raised:
            await agent.set_session_title(_SAVED_ID, "Renamed")
    finally:
        await agent.close()

    assert raised.value.code == SESSION_OPEN_ELSEWHERE
    assert raised.value.data == {"session_id": _SAVED_ID, "process_id": 4812}
    assert "(pid 4812)" in str(raised.value)
    assert sentry_events == []
