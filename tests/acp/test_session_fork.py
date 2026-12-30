from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from acp.schema import TextContentBlock
import httpx
import pytest
import respx

from tests.constants import CHAT_COMPLETIONS_PATH, MISTRAL_BASE_URL
from tests.stubs.fake_client import FakeClient
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import (
    InvalidRequestError,
    SessionNotFoundError,
    SessionOpenElsewhereError,
)
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.session import AppServerSession


@asynccontextmanager
async def _acp_agent() -> AsyncIterator[VibeAcpAgent]:
    host = LocalHarnessHost()
    agent = VibeAcpAgent(session_starter=host.start)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        yield agent
    finally:
        await agent.close()
        await host.close()


async def _save_session(agent: VibeAcpAgent, respx_mock: respx.MockRouter) -> str:
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(
            200,
            content=mistral_sse_payload("Hi.", None, finish_reason="stop"),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    session = await agent.new_session(cwd=str(Path.cwd()), mcp_servers=[])
    await agent.prompt(
        prompt=[TextContentBlock(type="text", text="hello")],
        session_id=session.session_id,
    )
    return session.session_id


@pytest.mark.asyncio
async def test_fork_session_forks_a_session_open_in_this_process(
    respx_mock: respx.MockRouter,
) -> None:
    async with _acp_agent() as agent:
        open_id = await _save_session(agent, respx_mock)

        response = await agent.fork_session(session_id=open_id, cwd=str(Path.cwd()))

        assert response.session_id != open_id
        assert open_id in agent.sessions
        assert response.session_id in agent.sessions


@pytest.mark.asyncio
async def test_fork_session_forks_a_saved_session_this_process_never_resumed(
    respx_mock: respx.MockRouter,
) -> None:
    async with _acp_agent() as writer:
        saved_id = await _save_session(writer, respx_mock)

    async with _acp_agent() as agent:
        response = await agent.fork_session(session_id=saved_id, cwd=str(Path.cwd()))

        assert response.session_id != saved_id
        assert response.session_id in agent.sessions
        assert saved_id not in agent.sessions


@pytest.mark.asyncio
async def test_fork_session_waits_for_this_process_to_finish_resuming_its_source(
    respx_mock: respx.MockRouter,
) -> None:
    async with _acp_agent() as writer:
        saved_id = await _save_session(writer, respx_mock)
    host = LocalHarnessHost()
    opened, release = asyncio.Event(), asyncio.Event()

    async def start_then_hold(options: LocalHarnessOptions) -> AppServerSession:
        session = await host.start(options)
        opened.set()
        await release.wait()
        return session

    agent = VibeAcpAgent(session_starter=start_then_hold)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        resume = asyncio.create_task(
            agent.resume_session(session_id=saved_id, cwd=str(Path.cwd()))
        )
        await opened.wait()
        fork = asyncio.create_task(
            agent.fork_session(session_id=saved_id, cwd=str(Path.cwd()))
        )
        # Lets the fork look up its source while the resume still holds.
        for _ in range(3):
            await asyncio.sleep(0)
        release.set()
        await resume
        response = await fork

        assert response.session_id != saved_id
        assert saved_id in agent.sessions
        assert response.session_id in agent.sessions
    finally:
        release.set()
        await agent.close()
        await host.close()


@pytest.mark.asyncio
async def test_fork_session_of_a_session_another_process_holds_says_so(
    respx_mock: respx.MockRouter,
) -> None:
    async with _acp_agent() as holder, _acp_agent() as agent:
        held_id = await _save_session(holder, respx_mock)

        with pytest.raises(SessionOpenElsewhereError):
            await agent.fork_session(session_id=held_id, cwd=str(Path.cwd()))

        assert agent.sessions == {}
        assert held_id in holder.sessions


@pytest.mark.asyncio
async def test_fork_session_of_an_unknown_session_answers_session_not_found() -> None:
    async with _acp_agent() as agent:
        with pytest.raises(SessionNotFoundError):
            await agent.fork_session(
                session_id="0f0e0d0c-0000-4000-8000-00000000dead", cwd=str(Path.cwd())
            )

        assert agent.sessions == {}


@pytest.mark.asyncio
async def test_fork_session_rejects_unknown_cursor_without_creating_a_fork(
    respx_mock: respx.MockRouter,
) -> None:
    async with _acp_agent() as agent:
        open_id = await _save_session(agent, respx_mock)

        with pytest.raises(InvalidRequestError, match="Unknown fork cursor"):
            await agent.fork_session(
                session_id=open_id, cwd=str(Path.cwd()), cursor_id="unknown"
            )

        assert list(agent.sessions) == [open_id]
        listed = await agent.list_sessions(cwd=str(Path.cwd()))
        assert [session.session_id for session in listed.sessions] == [open_id]
