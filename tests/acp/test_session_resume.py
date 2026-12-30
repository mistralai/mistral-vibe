from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
import tomllib

from acp import PROTOCOL_VERSION
from acp.schema import AgentMessageChunk, ToolCallStart, UserMessageChunk
import pytest
import pytest_asyncio
import tomli_w

from tests.stubs.fake_client import FakeClient
from tests.stubs.historical_session import write_historical_session
from vibe.acp.agent import VibeAcpAgent
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.session import AppServerSession
from vibe.core.config import VibeConfigSchema
from vibe.core.types import LLMMessage, Role

_SAVED_ID = "0f0e0d0c-0000-4000-8000-000000000002"
_HISTORY_UPDATES = (UserMessageChunk, AgentMessageChunk, ToolCallStart)


@pytest.fixture
def saved_session(config_dir: Path, tmp_path: Path) -> str:
    config_file = config_dir / "config.toml"
    raw = tomllib.loads(config_file.read_text(encoding="utf-8"))
    raw["session_logging"] = {"enabled": True, "save_dir": str(tmp_path / "logs")}
    config_file.write_text(tomli_w.dumps(raw), encoding="utf-8")
    write_historical_session(
        config=VibeConfigSchema.model_validate(raw),
        session_id=_SAVED_ID,
        messages=[
            LLMMessage(role=Role.user, content="hello"),
            LLMMessage(role=Role.assistant, content="hi there"),
        ],
    )
    return _SAVED_ID


@pytest_asyncio.fixture
async def agent_and_client() -> AsyncIterator[tuple[VibeAcpAgent, FakeClient]]:
    host = LocalHarnessHost()

    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        return await host.start(options)

    agent = VibeAcpAgent(session_starter=start_session)
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    try:
        yield agent, client
    finally:
        await agent.close()
        await host.close()


def _history_updates(client: FakeClient) -> list[object]:
    return [
        notification.update
        for notification in client._session_updates
        if isinstance(notification.update, _HISTORY_UPDATES)
    ]


@pytest.mark.asyncio
async def test_initialize_advertises_session_resume(
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
) -> None:
    agent, _ = agent_and_client

    response = await agent.initialize(protocol_version=PROTOCOL_VERSION)

    wire = response.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert wire["agentCapabilities"]["sessionCapabilities"]["resume"] == {}


@pytest.mark.asyncio
async def test_resume_after_load_does_not_replay_saved_history_twice(
    saved_session: str, agent_and_client: tuple[VibeAcpAgent, FakeClient]
) -> None:
    agent, client = agent_and_client
    cwd = str(Path.cwd())

    loaded = await agent.load_session(cwd=cwd, session_id=saved_session)

    assert loaded is not None
    assert _history_updates(client)
    assert {n.session_id for n in client._session_updates} == {saved_session}
    client._session_updates.clear()

    resumed = await agent.resume_session(session_id=saved_session, cwd=cwd)

    assert _history_updates(client) == []
    assert resumed.modes == loaded.modes
    assert resumed.config_options == loaded.config_options


@pytest.mark.asyncio
async def test_resume_session_restores_saved_session_without_replaying_history(
    saved_session: str, agent_and_client: tuple[VibeAcpAgent, FakeClient]
) -> None:
    agent, client = agent_and_client

    response = await agent.resume_session(session_id=saved_session, cwd=str(Path.cwd()))

    assert saved_session in agent.sessions
    assert _history_updates(client) == []
    assert response.modes is not None
    assert response.config_options
