from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import RequestError
from acp.schema import TextContentBlock
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp import agent as agent_module
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import RATE_LIMITED
from vibe.acp.session import AcpSession
from vibe.app_server.events import AppServerEvent
from vibe.app_server.models import (
    AccountBudgetView,
    AccountStatus,
    AccountView,
    AgentStatsSnapshot,
    PublicError,
    TurnErrorCode,
)
from vibe.app_server.session import AppServerSession, AppServerTurnError


def _agent_failing_with(
    error: PublicError, account_read: AsyncMock
) -> tuple[VibeAcpAgent, AcpSession]:
    app_server = MagicMock(spec=AppServerSession)
    app_server.turn_active = False
    app_server.unsolicited_events_pending = False
    app_server.resources = MagicMock()
    app_server.resources.runtime.stats = AgentStatsSnapshot()
    app_server.resources.account.read = account_read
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


async def _prompt_error(agent: VibeAcpAgent, session: AcpSession) -> RequestError:
    with pytest.raises(RequestError) as raised:
        await agent.prompt(session.id, [TextContentBlock(type="text", text="hello")])
    return raised.value


_USAGE_LIMIT = PublicError(
    code=TurnErrorCode.USAGE_LIMIT,
    message="Payment required",
    details={"provider": "mistral", "model": "devstral"},
)


@pytest.mark.asyncio
async def test_usage_limit_prompt_error_carries_the_allowance_reset_date() -> None:
    account = AccountView(
        status=AccountStatus.READY,
        budget=AccountBudgetView(
            usage_percentage=100.0, reset_at="2026-06-01T00:00:00Z"
        ),
    )
    agent, session = _agent_failing_with(_USAGE_LIMIT, AsyncMock(return_value=account))

    error = await _prompt_error(agent, session)

    assert error.code == RATE_LIMITED
    assert "June 1, 2026" in str(error)
    assert error.data == {
        "provider": "mistral",
        "model": "devstral",
        "reason": "usage_limit",
        "resetAt": "2026-06-01T00:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_usage_limit_prompt_error_survives_a_failed_account_read() -> None:
    agent, session = _agent_failing_with(
        _USAGE_LIMIT, AsyncMock(side_effect=RuntimeError("billing unavailable"))
    )

    error = await _prompt_error(agent, session)

    assert error.code == RATE_LIMITED
    assert error.data == {
        "provider": "mistral",
        "model": "devstral",
        "reason": "usage_limit",
    }


@pytest.mark.asyncio
async def test_usage_limit_prompt_error_does_not_wait_on_a_hung_account_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_module, "_RESET_AT_LOOKUP_TIMEOUT_SECONDS", 0)

    async def hang() -> AccountView:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    agent, session = _agent_failing_with(_USAGE_LIMIT, AsyncMock(side_effect=hang))

    error = await _prompt_error(agent, session)

    assert error.code == RATE_LIMITED
    assert error.data is not None
    assert "resetAt" not in error.data


@pytest.mark.asyncio
async def test_other_prompt_errors_do_not_read_the_account() -> None:
    account_read = AsyncMock()
    agent, session = _agent_failing_with(
        PublicError(code=TurnErrorCode.RATE_LIMIT, message="Too many requests"),
        account_read,
    )

    error = await _prompt_error(agent, session)

    assert error.code == RATE_LIMITED
    account_read.assert_not_awaited()
