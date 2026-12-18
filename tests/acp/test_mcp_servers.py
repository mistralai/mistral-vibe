from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from acp.schema import EnvVariable, McpServerStdio, TextContentBlock
import httpx
import pytest
import respx

from tests.constants import CHAT_COMPLETIONS_PATH, MISTRAL_BASE_URL
from tests.stubs.fake_client import FakeClient
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import ConfigurationError
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.protocol import SessionMCPServer, SessionMCPStdioServer
from vibe.app_server.session import AppServerSession

_STDIO_SERVER = McpServerStdio(
    name="workspace-tools",
    command="workspace-mcp",
    args=["--stdio"],
    env=[EnvVariable(name="TOKEN", value="secret")],
)


@asynccontextmanager
async def _agent_recording_mcp_servers() -> AsyncIterator[
    tuple[VibeAcpAgent, list[list[SessionMCPServer]]]
]:
    host = LocalHarnessHost()
    recorded: list[list[SessionMCPServer]] = []

    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        if not options.session_options.mcp_servers:
            return await host.start(options)
        recorded.append(options.session_options.mcp_servers)
        raise ValueError("stop before spawning MCP servers")

    agent = VibeAcpAgent(session_starter=start_session)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        yield agent, recorded
    finally:
        await agent.close()
        await host.close()


def _expected_stdio_server(cwd: Path) -> SessionMCPStdioServer:
    return SessionMCPStdioServer(
        name="workspace-tools",
        command="workspace-mcp",
        args=["--stdio"],
        env={"TOKEN": "secret"},
        cwd=str(cwd),
    )


def _new(agent: VibeAcpAgent, cwd: str) -> Awaitable[object]:
    return agent.new_session(cwd=cwd, mcp_servers=[_STDIO_SERVER])


def _load(agent: VibeAcpAgent, cwd: str) -> Awaitable[object]:
    return agent.load_session(
        cwd=cwd, session_id="saved-session", mcp_servers=[_STDIO_SERVER]
    )


def _resume(agent: VibeAcpAgent, cwd: str) -> Awaitable[object]:
    return agent.resume_session(
        session_id="saved-session", cwd=cwd, mcp_servers=[_STDIO_SERVER]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("open_session", [_new, _load, _resume])
async def test_stdio_mcp_server_runs_in_the_session_cwd(
    open_session: Callable[[VibeAcpAgent, str], Awaitable[object]], tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async with _agent_recording_mcp_servers() as (agent, recorded):
        with pytest.raises(ConfigurationError):
            await open_session(agent, str(workspace))

    assert recorded == [[_expected_stdio_server(workspace)]]


@pytest.mark.asyncio
async def test_forked_session_stdio_mcp_server_runs_in_the_fork_cwd(
    respx_mock: respx.MockRouter, tmp_path: Path
) -> None:
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(
            200,
            content=mistral_sse_payload("Hi.", None, finish_reason="stop"),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async with _agent_recording_mcp_servers() as (agent, recorded):
        source = await agent.new_session(cwd=str(Path.cwd()), mcp_servers=[])
        await agent.prompt(
            prompt=[TextContentBlock(type="text", text="hello")],
            session_id=source.session_id,
        )
        with pytest.raises(ConfigurationError):
            await agent.fork_session(
                session_id=source.session_id,
                cwd=str(workspace),
                mcp_servers=[_STDIO_SERVER],
            )

    assert recorded == [[_expected_stdio_server(workspace)]]
