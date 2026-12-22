from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

from acp import PromptResponse
from acp.schema import AgentMessageChunk, AvailableCommandsUpdate
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.commands.controller import AcpCommandController
from vibe.acp.commands.registry import AcpCommandRegistry
from vibe.acp.session import AcpSession
from vibe.app_server.models import (
    AccountBudgetView,
    AccountBudgetWindowView,
    AccountPlanKind,
    AccountPlanView,
    AccountStatus,
    AccountView,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from vibe.app_server.session import AppServerSession


def _controller_and_session(
    read: AsyncMock, *, dollar_skills: bool = False
) -> tuple[AcpCommandController, AcpSession, FakeClient]:
    client = FakeClient()

    controller = AcpCommandController(lambda: client, lambda: dollar_skills)
    app_server = MagicMock(spec=AppServerSession)
    app_server.resources = MagicMock()
    app_server.resources.runtime.skills = []
    app_server.resources.account.read = read
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )
    return controller, session, client


def _agent_messages(client: FakeClient) -> list[str]:
    return [
        notification.update.content.text
        for notification in client._session_updates
        if isinstance(notification.update, AgentMessageChunk)
        and hasattr(notification.update.content, "text")
    ]


async def _usage_reply(account: AccountView) -> str:
    controller, session, client = _controller_and_session(
        AsyncMock(return_value=account)
    )

    response = await controller.execute(session, "/usage", "message-1")

    assert isinstance(response, PromptResponse)
    assert response.stop_reason == "end_turn"
    return _agent_messages(client)[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("dollar_skills", [False, True])
async def test_usage_is_advertised_as_a_builtin_command(dollar_skills: bool) -> None:
    controller, session, client = _controller_and_session(
        AsyncMock(), dollar_skills=dollar_skills
    )

    await controller.send_commands(session)

    update = client._session_updates[-1].update
    assert isinstance(update, AvailableCommandsUpdate)
    names = [command.name for command in update.available_commands]
    assert "usage" in names
    assert "$usage" not in names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("budget", "expected"),
    [
        (
            AccountBudgetView(usage_percentage=42.4, reset_at="2026-12-01T00:00:00Z"),
            "Vibe plan: 42% used, resets on 1 Dec 2026.",
        ),
        (AccountBudgetView(usage_percentage=12, reset_at=None), "Vibe plan: 12% used."),
        (
            AccountBudgetView(
                usage_percentage=100, reset_at="2026-12-01T00:00:00Z", payg_enabled=True
            ),
            "Vibe plan: 100% used, resets on 1 Dec 2026. "
            "Pay-as-you-go is on: usage past 100% is billed.",
        ),
        (
            AccountBudgetView(usage_percentage=100, reset_at="2026-12-01T00:00:00Z"),
            "Vibe plan: 100% used, resets on 1 Dec 2026. "
            "Vibe Code is paused until it resets.",
        ),
    ],
)
async def test_usage_shows_plan_usage_and_reset(
    budget: AccountBudgetView, expected: str
) -> None:
    account = AccountView(
        status=AccountStatus.READY,
        plan=AccountPlanView(kind=AccountPlanKind.CHAT, name="PRO"),
        budget=budget,
    )

    assert await _usage_reply(account) == expected


# The week resets at a time of day, so its reset reads in the machine's own time zone.
_MONDAY_9AM = datetime(2026, 12, 14, 9, 0).astimezone().isoformat()


def _windows(week_used: float) -> list[AccountBudgetWindowView]:
    return [
        AccountBudgetWindowView(
            name="week", usage_percentage=week_used, resets_at=_MONDAY_9AM
        ),
        # A window /usage does not know is left out.
        AccountBudgetWindowView(name="day", usage_percentage=100, resets_at=None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("budget", "expected"),
    [
        (
            AccountBudgetView(
                usage_percentage=42.4,
                reset_at="2027-01-01T00:00:00Z",
                windows=_windows(70.2),
            ),
            "Vibe plan: 42% used, resets on 1 Jan 2027.\n"
            "- Week: 70% used, resets Mon 14 Dec 09:00.",
        ),
        # Rounded down: Billing still serves 99.6%, so the week is not paused.
        (
            AccountBudgetView(
                usage_percentage=42.4,
                reset_at="2027-01-01T00:00:00Z",
                windows=_windows(99.6),
            ),
            "Vibe plan: 42% used, resets on 1 Jan 2027.\n"
            "- Week: 99% used, resets Mon 14 Dec 09:00.",
        ),
        (
            AccountBudgetView(
                usage_percentage=60,
                reset_at="2027-01-01T00:00:00Z",
                windows=_windows(100),
            ),
            "Vibe plan: 60% used, resets on 1 Jan 2027.\n"
            "- Week: 100% used, resets Mon 14 Dec 09:00. "
            "Vibe Code is paused until it resets.",
        ),
        (
            AccountBudgetView(
                usage_percentage=60,
                reset_at="2027-01-01T00:00:00Z",
                payg_enabled=True,
                windows=_windows(100),
            ),
            "Vibe plan: 60% used, resets on 1 Jan 2027. "
            "Pay-as-you-go is on: usage past 100% is billed.\n"
            "- Week: 100% used, resets Mon 14 Dec 09:00.",
        ),
        # A used window without a reset time has started, whatever its reset.
        (
            AccountBudgetView(
                usage_percentage=60,
                reset_at="2027-01-01T00:00:00Z",
                windows=[AccountBudgetWindowView(name="week", usage_percentage=100)],
            ),
            "Vibe plan: 60% used, resets on 1 Jan 2027.\n"
            "- Week: 100% used. Vibe Code is paused until it resets.",
        ),
        # A week that has not started yet.
        (
            AccountBudgetView(
                usage_percentage=0,
                reset_at="2027-01-01T00:00:00Z",
                windows=[AccountBudgetWindowView(name="week", usage_percentage=0)],
            ),
            "Vibe plan: 0% used, resets on 1 Jan 2027.\n"
            "- Week: starts with your next request.",
        ),
    ],
)
async def test_usage_shows_the_week_with_its_reset(
    budget: AccountBudgetView, expected: str
) -> None:
    account = AccountView(
        status=AccountStatus.READY,
        plan=AccountPlanView(kind=AccountPlanKind.CHAT, name="PRO"),
        budget=budget,
    )

    assert await _usage_reply(account) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("account", "expected"),
    [
        (
            AccountView(
                status=AccountStatus.READY,
                plan=AccountPlanView(kind=AccountPlanKind.API, name="workspace"),
            ),
            "Your API key is billed per use, so there is no Vibe plan usage to show.",
        ),
        (
            AccountView(status=AccountStatus.MISSING_KEY),
            "Sign in to Mistral to see your Vibe plan usage.",
        ),
        (
            AccountView(status=AccountStatus.UNAUTHORIZED),
            "Sign in to Mistral to see your Vibe plan usage.",
        ),
        (
            AccountView(status=AccountStatus.UNAVAILABLE),
            "No Vibe plan usage to show. It needs a Vibe plan and a Mistral model.",
        ),
        (
            AccountView(
                status=AccountStatus.READY,
                plan=AccountPlanView(
                    kind=AccountPlanKind.CHAT, name="TEAM", title="Team"
                ),
            ),
            "Couldn't read your Team plan usage. Your admin can see it.",
        ),
        (
            AccountView(
                status=AccountStatus.READY,
                plan=AccountPlanView(kind=AccountPlanKind.CHAT, name="team"),
            ),
            "Couldn't read your Team plan usage. Your admin can see it.",
        ),
        (
            AccountView(
                status=AccountStatus.READY,
                plan=AccountPlanView(
                    kind=AccountPlanKind.CHAT, name="INDIVIDUAL", title="Pro"
                ),
            ),
            "Couldn't read your Vibe plan usage. Try again in a moment.",
        ),
        (
            AccountView(
                status=AccountStatus.READY,
                plan=AccountPlanView(kind=AccountPlanKind.CHAT, name="FREE"),
            ),
            "Couldn't read your Vibe plan usage. Try again in a moment.",
        ),
        (
            AccountView(
                status=AccountStatus.READY,
                plan=AccountPlanView(kind=AccountPlanKind.MISTRAL_CODE, name="X"),
            ),
            "Codestral keys have no Vibe plan usage to show.",
        ),
        (
            AccountView(
                status=AccountStatus.UNAVAILABLE,
                plan=AccountPlanView(kind=AccountPlanKind.MISTRAL_CODE, name="X"),
            ),
            "Codestral keys have no Vibe plan usage to show.",
        ),
        (
            AccountView(
                status=AccountStatus.UNAVAILABLE,
                plan=AccountPlanView(
                    kind=AccountPlanKind.CHAT, name="TEAM", title="Team"
                ),
            ),
            "Vibe plan usage only counts Mistral models. "
            "Switch to a Mistral model to see it.",
        ),
    ],
)
async def test_usage_explains_missing_budget(
    account: AccountView, expected: str
) -> None:
    assert await _usage_reply(account) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        AppServerResponseError(
            ProtocolError(code=ProtocolErrorCode.INTERNAL_ERROR, message="boom")
        ),
        ConnectionError("app server gone"),
    ],
)
async def test_usage_replies_when_the_account_read_fails(error: Exception) -> None:
    controller, session, client = _controller_and_session(AsyncMock(side_effect=error))

    response = await controller.execute(session, "/usage", "message-1")

    assert isinstance(response, PromptResponse)
    assert response.stop_reason == "end_turn"
    assert _agent_messages(client)[-1] == (
        "Couldn't read your Vibe plan usage. Try again later."
    )
