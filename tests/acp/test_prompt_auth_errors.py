from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import RequestError
from acp.schema import TextContentBlock
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import (
    CONFIGURATION_ERROR,
    CREDENTIAL_UNAVAILABLE,
    UNAUTHENTICATED,
)
from vibe.acp.session import AcpSession
from vibe.app_server.events import AppServerEvent
from vibe.app_server.models import AgentStatsSnapshot, PublicError, TurnErrorCode
from vibe.app_server.session import AppServerSession, AppServerTurnError


def _agent_whose_turn_fails(error: PublicError) -> tuple[VibeAcpAgent, AcpSession]:
    app_server = MagicMock(spec=AppServerSession)
    app_server.turn_active = False
    app_server.unsolicited_events_pending = False
    app_server.resources = MagicMock()
    app_server.resources.runtime.stats = AgentStatsSnapshot()
    app_server.state.turns = []

    async def act(*_args: Any, **_kwargs: Any) -> AsyncIterator[AppServerEvent]:
        raise AppServerTurnError(error)
        yield

    app_server.act = act
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=MagicMock(),
    )
    agent = VibeAcpAgent()
    agent.client = FakeClient()
    agent.sessions[session.id] = session
    cast(Any, agent)._command_controller.execute = AsyncMock(return_value=None)
    cast(Any, agent)._record_skill_command = MagicMock()
    cast(Any, agent)._prepare_turn_input = AsyncMock(return_value=MagicMock())
    return agent, session


async def _prompt_error(error: PublicError) -> RequestError:
    agent, session = _agent_whose_turn_fails(error)
    with pytest.raises(RequestError) as exc_info:
        await agent.prompt(session.id, [TextContentBlock(type="text", text="hello")])
    return exc_info.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("expired", "Your Mistral sign-in has expired. Sign in again and retry."),
        ("rejected", "Your Mistral sign-in was rejected. Sign in again and retry."),
        ("missing", "You are not signed in to Mistral. Sign in and retry."),
    ],
)
async def test_sign_in_refused_mid_turn_asks_the_editor_to_sign_in_again(
    reason: str, message: str
) -> None:
    error = await _prompt_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message=message,
            details={"provider": "mistral", "reason": reason},
        )
    )

    assert error.code == UNAUTHENTICATED
    assert str(error) == message


@pytest.mark.asyncio
async def test_unreadable_sign_in_mid_turn_is_a_retryable_error() -> None:
    message = (
        "Your Mistral sign-in couldn't be checked right now (the computer may be "
        "asleep or offline). Nothing was sent to the model; retry in a moment."
    )

    error = await _prompt_error(
        PublicError(
            code=TurnErrorCode.CREDENTIAL_UNAVAILABLE,
            message=message,
            details={"provider": "mistral", "reason": "unavailable"},
        )
    )

    assert error.code == CREDENTIAL_UNAVAILABLE
    assert str(error) == message
    assert error.data == {"retryable": True}


@pytest.mark.asyncio
async def test_invalid_model_mid_turn_remains_a_configuration_error() -> None:
    message = "Model 'unknown-model' was not found."

    error = await _prompt_error(
        PublicError(
            code=TurnErrorCode.INVALID_MODEL,
            message=message,
            details={"provider": "mistral", "model": "unknown-model"},
        )
    )

    assert error.code == CONFIGURATION_ERROR
    assert str(error) == message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "details",
    [
        {"provider": "mistral", "reason": "http_forbidden"},
        {"provider": "mistral", "httpStatus": 403},
    ],
)
async def test_http_forbidden_mid_turn_remains_a_configuration_error(
    details: dict[str, Any],
) -> None:
    message = "Your organization does not have access to this model."

    error = await _prompt_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY, message=message, details=details
        )
    )

    assert error.code == CONFIGURATION_ERROR
    assert str(error) == message
