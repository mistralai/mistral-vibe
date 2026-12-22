from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp import RequestError
from acp.schema import TextContentBlock
from pydantic import JsonValue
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


def _budget_denial(reason: JsonValue, message: str) -> PublicError:
    """A 402 as the runtime reports it: the gateway's error type and sentence."""
    return PublicError(
        code=TurnErrorCode.USAGE_LIMIT,
        message=message,
        details={
            "provider": "mistral",
            "model": "devstral",
            "reason": reason,
            "message": message,
        },
    )


_WEEK_SPENT = (
    "Your weekly Vibe budget of 100 USD is used up. It resets at 2026-12-14 09:00 UTC."
)


@pytest.mark.asyncio
async def test_a_spent_budget_window_shows_billings_sentence() -> None:
    account_read = AsyncMock()
    agent, session = _agent_failing_with(
        _budget_denial("billing_vibe_budget_exhausted", _WEEK_SPENT), account_read
    )

    error = await _prompt_error(agent, session)

    assert error.code == RATE_LIMITED
    assert str(error) == _WEEK_SPENT
    # The month's reset date is not the week's.
    assert error.data == {
        "provider": "mistral",
        "model": "devstral",
        "reason": "usage_limit",
    }
    account_read.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_admins_spending_limit_shows_billings_sentence() -> None:
    """Not the month's reset: an admin can raise the limit now."""
    sentence = "User spending limit of 40 EUR reached. Ask an admin to raise it."
    account_read = AsyncMock()
    agent, session = _agent_failing_with(
        _budget_denial("billing_spend_limit_user", sentence), account_read
    )

    error = await _prompt_error(agent, session)

    assert error.code == RATE_LIMITED
    assert str(error) == sentence
    account_read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "denial",
    [
        # Billing before budget denials named their window.
        _budget_denial("billing_vibe_budget_exhausted", "Vibe budget exhausted."),
        # A refusal that is not Billing's.
        _budget_denial("http_payment_required", "Payment required"),
        # A reason that is not a string is not a budget's.
        _budget_denial(["billing_vibe_budget_exhausted"], _WEEK_SPENT),
        _USAGE_LIMIT,
    ],
)
async def test_other_usage_limits_keep_the_allowance_reset_date(
    denial: PublicError,
) -> None:
    account = AccountView(
        status=AccountStatus.READY,
        budget=AccountBudgetView(
            usage_percentage=100.0, reset_at="2026-06-01T00:00:00Z"
        ),
    )
    agent, session = _agent_failing_with(denial, AsyncMock(return_value=account))

    error = await _prompt_error(agent, session)

    assert str(error) == "You're out of Vibe allowance. It resets on June 1, 2026."
    assert error.data is not None
    assert error.data["resetAt"] == "2026-06-01T00:00:00+00:00"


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
