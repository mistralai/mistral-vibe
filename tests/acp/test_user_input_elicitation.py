from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp.agent.connection import AgentSideConnection
import pytest

from vibe.acp.agent import VibeAcpAgent
from vibe.acp.session import AcpSession
from vibe.app_server.models import (
    OpenCallbackState,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    UserInputCallbackDetail,
)
from vibe.app_server.protocol import CallbackResultError
from vibe.app_server.session import AppServerSession
from vibe.questions import QuestionChoice, UserQuestion, UserQuestionRequest


@pytest.mark.asyncio
async def test_elicitation_answer_with_invalid_content_rejects_the_callback() -> None:
    peer_socket, agent_socket = socket.socketpair()
    peer_reader, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    agent = VibeAcpAgent()
    connection = AgentSideConnection(
        lambda _client: agent, agent_writer, agent_reader, use_unstable_protocol=True
    )
    app_server = MagicMock(spec=AppServerSession)
    app_server.reject_callback = AsyncMock()
    session = AcpSession(
        session_id="session-1",
        app_server=app_server,
        cwd=Path.cwd(),
        commands=MagicMock(),
    )
    detail = UserInputCallbackDetail(
        request=UserQuestionRequest(
            questions=[
                UserQuestion(
                    question="Continue?",
                    options=[QuestionChoice(label="Yes"), QuestionChoice(label="No")],
                )
            ]
        )
    )
    callback = PublicCallbackEntry(
        id="callback:question-1",
        session_id=session.id,
        turn_id="turn-1",
        callback_id="question-1",
        title="Question",
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        created_at=1,
        updated_at=1,
        detail=detail,
        state=OpenCallbackState(),
    )
    try:
        answering = asyncio.create_task(
            cast(Any, agent)._answer_user_input(session, callback, detail)
        )
        request = json.loads(await asyncio.wait_for(peer_reader.readline(), timeout=5))
        assert request["method"] == "elicitation/create"
        response = {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"action": "accept", "content": {"q0": None}},
        }
        peer_writer.write(json.dumps(response).encode() + b"\n")
        await peer_writer.drain()
        await asyncio.wait_for(answering, timeout=5)

        app_server.reject_callback.assert_awaited_once_with(
            "question-1",
            CallbackResultError(
                message="Elicitation response does not match the requested schema"
            ),
        )
    finally:
        await connection.close()
        peer_writer.close()
