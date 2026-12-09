from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp.schema import AvailableCommandsUpdate, Implementation, TextContentBlock
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.commands.registry import AcpCommandRegistry
from vibe.acp.session import AcpSession
from vibe.app_server.events import AppServerEvent
from vibe.app_server.models import AgentStatsSnapshot, SkillSummary
from vibe.app_server.session import AppServerSession

_T3_CODE = "t3-code-provider-test"


def _agent(client_name: str) -> tuple[VibeAcpAgent, AcpSession, FakeClient]:
    app_server = MagicMock(spec=AppServerSession)
    app_server.turn_active = False
    app_server.unsolicited_events_pending = False
    app_server.resources = MagicMock()
    app_server.resources.runtime.stats = AgentStatsSnapshot()
    app_server.resources.runtime.skills = [
        SkillSummary(name="review", description="Review code", prompt="review"),
        SkillSummary(
            name="hidden", description="Hidden", prompt="hidden", user_invocable=False
        ),
    ]
    app_server.resources.config.reload = AsyncMock()
    app_server.resources.feedback.should_show = AsyncMock(return_value=False)
    app_server.resources.workspace.prepare_prompt = AsyncMock(
        side_effect=lambda text, **_kwargs: MagicMock(prompt_text=text, images=[])
    )
    app_server.state.turns = []
    app_server.acted = []

    async def act(text: str, **_kwargs: Any) -> AsyncIterator[AppServerEvent]:
        app_server.acted.append(text)
        return
        yield

    app_server.act = act
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )
    client = FakeClient()
    agent = VibeAcpAgent()
    agent.client = client
    agent.client_info = Implementation(name=client_name, version="1.0.0")
    agent.sessions[session.id] = session
    return agent, session, client


async def _advertised_names(client_name: str) -> list[str]:
    agent, session, client = _agent(client_name)
    await agent.prompt(session.id, [TextContentBlock(type="text", text="/reload")])
    updates = [
        notification.update
        for notification in client._session_updates
        if isinstance(notification.update, AvailableCommandsUpdate)
    ]
    return [command.name for command in updates[-1].available_commands]


async def _run(client_name: str, text: str) -> tuple[list[str], Any]:
    agent, session, _client = _agent(client_name)
    await agent.prompt(session.id, [TextContentBlock(type="text", text=text)])
    app_server = cast(Any, session.app_server)
    return app_server.acted, app_server.resources.telemetry.record


@pytest.mark.asyncio
async def test_t3_code_sees_skills_with_a_dollar_prefix() -> None:
    names = await _advertised_names(_T3_CODE)

    assert "$review" in names
    assert "review" not in names
    assert "$hidden" not in names
    assert "help" in names


@pytest.mark.asyncio
@pytest.mark.parametrize("client_name", ["zed", "JetBrains.IU", "mistral-vibe-vscode"])
async def test_other_clients_see_skills_with_plain_names(client_name: str) -> None:
    names = await _advertised_names(client_name)

    assert "review" in names
    assert "$review" not in names


@pytest.mark.asyncio
async def test_t3_code_dollar_skill_prompt_runs_the_skill() -> None:
    acted, record = await _run(_T3_CODE, "$review the auth module")

    assert acted == ["/review the auth module"]
    record.assert_called_once_with(
        "vibe.slash_command_used", {"command": "review", "command_type": "skill"}
    )


@pytest.mark.asyncio
async def test_t3_code_unknown_dollar_prompt_stays_plain_text() -> None:
    acted, record = await _run(_T3_CODE, "$foo costs a lot")

    assert acted == ["$foo costs a lot"]
    record.assert_not_called()


@pytest.mark.asyncio
async def test_other_client_dollar_skill_prompt_stays_plain_text() -> None:
    acted, record = await _run("zed", "$review the auth module")

    assert acted == ["$review the auth module"]
    record.assert_not_called()
