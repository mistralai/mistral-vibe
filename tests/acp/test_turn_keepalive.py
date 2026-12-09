from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp.schema import PromptResponse, TextContentBlock, UsageUpdate
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp import agent as agent_module
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.session import AcpSession
from vibe.app_server.events import AppServerEvent, TurnRetrying
from vibe.app_server.models import AgentStatsSnapshot, PublicRetryCategory
from vibe.app_server.protocol import TurnRetryingParams
from vibe.app_server.session import AppServerSession


def _agent_with_slow_turn(
    first_events: list[AppServerEvent], turn_released: asyncio.Event
) -> tuple[VibeAcpAgent, AcpSession, FakeClient]:
    app_server = MagicMock(spec=AppServerSession)
    app_server.turn_active = False
    app_server.unsolicited_events_pending = False
    app_server.resources = MagicMock()
    app_server.resources.runtime.stats = AgentStatsSnapshot()
    app_server.resources.feedback.should_show = AsyncMock(return_value=False)
    app_server.state.turns = []

    async def act(*_args: Any, **_kwargs: Any) -> AsyncIterator[AppServerEvent]:
        for event in first_events:
            yield event
        await turn_released.wait()

    app_server.act = act
    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=MagicMock(),
    )
    agent = VibeAcpAgent()
    client = FakeClient()
    agent.client = client
    agent.sessions[session.id] = session
    cast(Any, agent)._command_controller.execute = AsyncMock(return_value=None)
    cast(Any, agent)._record_skill_command = MagicMock()
    cast(Any, agent)._prepare_turn_input = AsyncMock(return_value=MagicMock())
    return agent, session, client


def _usage_updates(client: FakeClient) -> int:
    return sum(
        isinstance(notification.update, UsageUpdate)
        for notification in client._session_updates
    )


async def _wait_for_usage_updates(client: FakeClient, count: int) -> None:
    async def poll() -> None:
        while _usage_updates(client) < count:
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), timeout=5)


@pytest.mark.asyncio
async def test_retry_sends_a_standard_session_update() -> None:
    retrying = TurnRetrying(
        TurnRetryingParams(
            session_id="session",
            category=PublicRetryCategory.RATE_LIMITED,
            detail="HTTP 429",
        )
    )
    turn_released = asyncio.Event()
    agent, session, client = _agent_with_slow_turn([retrying], turn_released)

    prompt = asyncio.create_task(
        agent.prompt(session.id, [TextContentBlock(type="text", text="hi")])
    )
    try:
        await _wait_for_usage_updates(client, 1)
    finally:
        turn_released.set()
        await prompt

    assert [method for method, _ in client.ext_notifications] == ["session/retrying"]


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["completed", "cancelled"])
async def test_silent_turn_sends_usage_update_keepalives_until_it_ends(
    monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    monkeypatch.setattr(agent_module, "TURN_KEEPALIVE_INTERVAL_SECONDS", 0.01)
    turn_released = asyncio.Event()
    agent, session, client = _agent_with_slow_turn([], turn_released)

    prompt = asyncio.create_task(
        agent.prompt(session.id, [TextContentBlock(type="text", text="hi")])
    )
    await _wait_for_usage_updates(client, 2)
    if end == "completed":
        turn_released.set()
    else:
        prompt.cancel()
    response: PromptResponse = await prompt
    await asyncio.sleep(0)
    sent_by_turn_end = _usage_updates(client)
    await asyncio.sleep(0.1)

    assert response.stop_reason == ("end_turn" if end == "completed" else end)
    assert _usage_updates(client) == sent_by_turn_end
