from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
import sys
import tomllib

from acp.schema import EnvVariable, McpServerStdio, TextContentBlock
import httpx
import pytest
import respx
import tomli_w

from tests.constants import CHAT_COMPLETIONS_PATH, MISTRAL_BASE_URL
from tests.stubs import fake_mcp_stdio_server
from tests.stubs.fake_client import FakeClient
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import ConfigurationError
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.models import MCPSourceStatus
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


@pytest.mark.asyncio
async def test_acp_session_skips_starting_user_mcp_server_excluded_by_vibe_enabled_tools(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reproduces #2038 end-to-end through ACP + Unified Harness.

    *Prepare*: ``usersrv`` in ``~/.vibe/config.toml`` runs a script that records
    a marker file and fails on startup; ``VIBE_ENABLED_TOOLS`` allows only
    ``clientsrv_*``; ACP ``session/new`` supplies ``clientsrv``.
    *Do*: Open the ACP session and wait for background MCP discovery to settle.
    *Assert*: ``clientsrv`` starts and exposes its tools, ``usersrv`` is never
    spawned, and no connection failure error or notice is emitted.
    """
    usersrv_marker = tmp_path / "usersrv-spawned.marker"
    usersrv_script = tmp_path / "failing_usersrv.py"
    usersrv_script.write_text(
        f"from pathlib import Path; import sys\n"
        f"Path({str(usersrv_marker)!r}).write_text('spawned', encoding='utf-8')\n"
        f"sys.exit(1)\n",
        encoding="utf-8",
    )
    config_path = config_dir / "config.toml"
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    config["mcp_servers"] = [
        {
            "name": "usersrv",
            "transport": "stdio",
            "command": [sys.executable, str(usersrv_script)],
        }
    ]
    config_path.write_text(tomli_w.dumps(config), encoding="utf-8")
    monkeypatch.setenv("VIBE_ENABLED_TOOLS", '["clientsrv_*"]')

    clientsrv_log = tmp_path / "clientsrv.log"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    acp_clientsrv = McpServerStdio(
        name="clientsrv",
        command=sys.executable,
        args=[str(fake_mcp_stdio_server.__file__), str(clientsrv_log)],
        env=[],
    )

    host = LocalHarnessHost()
    agent = VibeAcpAgent(session_starter=host.start)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        opened = await agent.new_session(
            cwd=str(workspace), mcp_servers=[acp_clientsrv]
        )
        acp_session = agent.sessions[opened.session_id]
        await acp_session.app_server.resources.runtime.wait_until_ready()
        discovery_tasks = [
            task
            for task in asyncio.all_tasks()
            if task.get_name() == "vibe-mcp-discovery"
        ]
        if discovery_tasks:
            await asyncio.gather(*discovery_tasks, return_exceptions=True)

        mcp_state = await acp_session.app_server.resources.mcp.read()
        sources = {source.name: source for source in mcp_state.sources}

        assert clientsrv_log.exists()
        assert not usersrv_marker.exists()
        assert sources["clientsrv"].status is MCPSourceStatus.ENABLED
        assert any(
            tool.name == "echo" and tool.enabled for tool in sources["clientsrv"].tools
        )
        assert sources["usersrv"].status is MCPSourceStatus.DISABLED
        assert sources["usersrv"].tools == []
        assert mcp_state.discovery_errors == {}
        assert not any(
            "usersrv" in str(notification) and "failed to connect" in str(notification)
            for notification in client._session_updates
        )
    finally:
        await agent.close()
        await host.close()
