from __future__ import annotations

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
