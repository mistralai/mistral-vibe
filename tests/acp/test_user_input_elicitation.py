from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp.agent.connection import AgentSideConnection
from acp.schema import ElicitationStringPropertySchema
import pytest

from vibe.acp.agent import VibeAcpAgent, _build_elicitation_schema, _elicit_user_answers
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


def test_build_elicitation_schema_includes_question_context_when_present() -> None:
    request = UserQuestionRequest(
        questions=[
            UserQuestion(
                question="Enqueue PR #90905?",
                context="CI is green and lgtm passed.",
                options=[QuestionChoice(label="Yes"), QuestionChoice(label="No")],
            ),
            UserQuestion(
                question="Keep branch?",
                context="   ",
                options=[QuestionChoice(label="Yes"), QuestionChoice(label="No")],
            ),
        ]
    )
    schema = _build_elicitation_schema(request)
    assert schema.properties is not None
    assert (
        schema.properties["q0"].description
        == "Enqueue PR #90905?\n\nCI is green and lgtm passed."
    )
    assert schema.properties["q1"].description == "Keep branch?"


def test_elicitation_schema_marks_recommended_title_and_keeps_raw_const() -> None:
    request = UserQuestionRequest(
        questions=[
            UserQuestion(
                question="Which database?",
                options=[
                    QuestionChoice(label="PostgreSQL", recommended=True),
                    QuestionChoice(label="SQLite (Recommended)", recommended=True),
                    QuestionChoice(label="  (Recommended)  ", recommended=True),
                    QuestionChoice(label="MySQL"),
                ],
            )
        ]
    )

    schema = _build_elicitation_schema(request)
    assert schema.properties is not None
    prop = schema.properties["q0"]
    assert isinstance(prop, ElicitationStringPropertySchema)
    assert prop.one_of is not None
    assert [(opt.const, opt.title) for opt in prop.one_of] == [
        ("PostgreSQL", "PostgreSQL (Recommended)"),
        ("SQLite (Recommended)", "SQLite (Recommended)"),
        ("  (Recommended)  ", "(Recommended)"),
        ("MySQL", "MySQL"),
    ]

    answers = _elicit_user_answers(schema, request, {"q0": "PostgreSQL"})
    assert [(a.answer, a.is_other) for a in answers] == [("PostgreSQL", False)]
