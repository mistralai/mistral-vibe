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
from vibe.acp.commands.controller import RetryTurn
from vibe.acp.exceptions import MODEL_REQUIRES_UPGRADE
from vibe.acp.session import AcpSession
from vibe.app_server.events import AppServerEvent
from vibe.app_server.models import AgentStatsSnapshot
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from vibe.app_server.session import AppServerSession

_LOCKED_MODEL = ProtocolError(
    code=ProtocolErrorCode.FORBIDDEN,
    message="GLM 5.3 Flash (Mistral Hosted) requires a plan upgrade",
    data={"reason": "model_requires_upgrade", "model": "glm-5.3-flash"},
)


async def _refused_turn(*_args: Any, **_kwargs: Any) -> AsyncIterator[AppServerEvent]:
    raise AppServerResponseError(_LOCKED_MODEL)
    yield


def _agent_on_a_locked_model(
    command_result: RetryTurn | None,
) -> tuple[VibeAcpAgent, AcpSession]:
    app_server = MagicMock(spec=AppServerSession)
    app_server.turn_active = False
    app_server.unsolicited_events_pending = False
    app_server.resources = MagicMock()
    app_server.resources.runtime.stats = AgentStatsSnapshot()
    app_server.state.turns = []
    app_server.act = _refused_turn
    app_server.retry = _refused_turn
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=MagicMock(),
    )
    agent = VibeAcpAgent()
    agent.client = FakeClient()
    agent.sessions[session.id] = session
    cast(Any, agent)._command_controller.execute = AsyncMock(
        return_value=command_result
    )
    cast(Any, agent)._record_skill_command = MagicMock()
    cast(Any, agent)._prepare_turn_input = AsyncMock(return_value=MagicMock())
    return agent, session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "command_result"),
    [("hello", None), ("/retry", RetryTurn("turn-1", ""))],
    ids=["prompt", "retry"],
)
async def test_a_turn_on_a_locked_model_asks_to_pick_another_without_reporting(
    text: str, command_result: RetryTurn | None, sentry_events: list[dict[str, Any]]
) -> None:
    agent, session = _agent_on_a_locked_model(command_result)

    with pytest.raises(RequestError) as raised:
        await agent.prompt(session.id, [TextContentBlock(type="text", text=text)])

    assert raised.value.code == MODEL_REQUIRES_UPGRADE
    assert str(raised.value) == (
        "GLM 5.3 Flash (Mistral Hosted) requires a plan upgrade. "
        "Pick another model, then send your message again."
    )
    assert raised.value.data == {
        "reason": "model_requires_upgrade",
        "model": "glm-5.3-flash",
    }
    assert sentry_events == []
