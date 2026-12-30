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
from vibe.acp.exceptions import InvalidRequestError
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
@pytest.mark.parametrize(
    ("result", "expected_message"),
    [
        (
            {"action": "accept", "content": {"q0": None}},
            "Elicitation response does not match the requested schema",
        ),
        ({"action": "accept", "content": {}}, "The user left question 1 unanswered"),
        ({"action": "accept"}, "The user left question 1 unanswered"),
    ],
)
async def test_elicitation_answer_with_invalid_or_empty_content_rejects_the_callback(
    result: dict[str, Any], expected_message: str
) -> None:
    peer_socket, agent_socket = socket.socketpair()
    peer_reader, peer_writer = await asyncio.open_connection(sock=peer_socket)
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    agent = VibeAcpAgent()
    connection = AgentSideConnection(
        lambda _client: agent, agent_writer, agent_reader, use_unstable_protocol=True
    )
    app_server = MagicMock(spec=AppServerSession)
    app_server.reject_callback = AsyncMock()
    app_server.deny_callback = AsyncMock()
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
        response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        peer_writer.write(json.dumps(response).encode() + b"\n")
        await peer_writer.drain()
        await asyncio.wait_for(answering, timeout=5)

        app_server.reject_callback.assert_awaited_once_with(
            "question-1", CallbackResultError(message=expected_message)
        )
        app_server.deny_callback.assert_not_awaited()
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

    answers = _elicit_user_answers(request, {"q0": "PostgreSQL"})
    assert [(a.answer, a.is_other) for a in answers] == [("PostgreSQL", False)]


def test_elicitation_offers_other_text_unless_hidden() -> None:
    choices = [QuestionChoice(label="Yes"), QuestionChoice(label="No")]
    request = UserQuestionRequest(
        questions=[
            UserQuestion(question="Continue?", options=choices),
            UserQuestion(question="Which?", options=choices, multi_select=True),
            UserQuestion(question="Ship?", options=choices, hide_other=True),
        ]
    )

    schema = _build_elicitation_schema(request)
    assert schema.properties is not None
    assert list(schema.properties) == ["q0", "q0_other", "q1", "q1_other", "q2"]
    assert schema.required == ["q2"]

    answers = _elicit_user_answers(
        request,
        {
            "q0_other": " Later ",
            "q1": ["Yes"],
            "q1_other": "Maybe",
            "q2": "No",
            "q2_other": "Ignored",
        },
    )
    assert [(a.answer, a.is_other) for a in answers] == [
        ("Later", True),
        ("Yes, Maybe", True),
        ("No", False),
    ]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ({"q0": "Yes", "q0_other": "  "}, ("Yes", False)),
        ({"q0": "Yes", "q0_other": "Later"}, ("Later", True)),
    ],
)
def test_elicitation_other_text_wins_unless_blank(
    content: dict[str, Any], expected: tuple[str, bool]
) -> None:
    request = UserQuestionRequest(
        questions=[
            UserQuestion(
                question="Continue?",
                options=[QuestionChoice(label="Yes"), QuestionChoice(label="No")],
            )
        ]
    )

    answers = _elicit_user_answers(request, content)
    assert [(a.answer, a.is_other) for a in answers] == [expected]


@pytest.mark.parametrize(
    ("content", "number"),
    [
        ({"q0": "Yes"}, 2),
        ({"q0": "Yes", "q1": []}, 2),
        ({"q0": "Yes", "q1": [], "q1_other": " "}, 2),
        ({"q0": "Yes", "q1_other": ""}, 2),
        ({"q0": "", "q1": ["No"]}, 1),
        ({"q0": "", "q0_other": " ", "q1": ["No"]}, 1),
        ({"q0": "Yes", "q1": ["No"], "q2": ""}, 3),
    ],
)
def test_elicitation_rejects_an_unanswered_question(
    content: dict[str, Any], number: int
) -> None:
    choices = [QuestionChoice(label="Yes"), QuestionChoice(label="No")]
    request = UserQuestionRequest(
        questions=[
            UserQuestion(question="Continue?", options=choices),
            UserQuestion(question="Which?", options=choices, multi_select=True),
            UserQuestion(question="Ship?", options=choices, hide_other=True),
        ]
    )

    with pytest.raises(
        InvalidRequestError, match=rf"^The user left question {number} unanswered$"
    ):
        _elicit_user_answers(request, content)
