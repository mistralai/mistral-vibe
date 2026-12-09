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
from vibe.acp.exceptions import SESSION_ENDED
from vibe.acp.session import AcpSession
from vibe.app_server.client import AppServerConnectionClosed
from vibe.app_server.events import AppServerEvent
from vibe.app_server.models import AgentStatsSnapshot
from vibe.app_server.session import AppServerSession

_CLOSED = AppServerConnectionClosed("App server client closed")


def _agent_with_closed_connection(
    *, turn_active: bool = False
) -> tuple[VibeAcpAgent, AcpSession]:
    app_server = MagicMock(spec=AppServerSession)
    app_server.turn_active = turn_active
    app_server.unsolicited_events_pending = False
    app_server.resources = MagicMock()
    app_server.resources.runtime.stats = AgentStatsSnapshot()
    app_server.resources.config.write_model = AsyncMock(side_effect=_CLOSED)
    app_server.interrupt = AsyncMock(side_effect=_CLOSED)
    app_server.state.turns = []

    async def act(*_args: Any, **_kwargs: Any) -> AsyncIterator[AppServerEvent]:
        raise _CLOSED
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


@pytest.mark.asyncio
async def test_a_model_change_on_a_closed_connection_asks_for_a_new_session(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent, session = _agent_with_closed_connection()

    with pytest.raises(RequestError) as raised:
        await agent.set_config_option(
            config_id="model", session_id=session.id, value="small"
        )

    assert raised.value.code == SESSION_ENDED
    assert "Start a new session" in str(raised.value)
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_on_a_closed_connection_asks_for_a_new_session(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent, session = _agent_with_closed_connection()

    with pytest.raises(RequestError) as raised:
        await agent.prompt(session.id, [TextContentBlock(type="text", text="hi")])

    assert raised.value.code == SESSION_ENDED
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_cancel_on_a_closed_connection_is_a_no_op(
    sentry_events: list[dict[str, Any]],
) -> None:
    agent, session = _agent_with_closed_connection(turn_active=True)

    await agent.cancel(session.id)

    assert sentry_events == []
