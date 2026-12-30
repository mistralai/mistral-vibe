from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
import tomllib
from typing import Any

import pytest
import pytest_asyncio
import tomli_w

from mistralai_vibe_local_harness.vibe import HarnessSessionBusyError
from mistralai_vibe_local_harness.vibe._storage import SessionLease
from tests.stubs.fake_client import FakeClient
from tests.stubs.historical_session import write_historical_session
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.session import AcpSession
from vibe.app_server._runtime_resources import RuntimeResource
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.session import AppServerSession
from vibe.core.config import VibeConfigSchema
from vibe.core.types import LLMMessage, Role

_SAVED_ID = "0f0e0d0c-0000-4000-8000-000000007853"


@pytest.fixture
def session_save_dir(config_dir: Path, tmp_path: Path) -> Path:
    save_dir = tmp_path / "logs"
    config_file = config_dir / "config.toml"
    raw = tomllib.loads(config_file.read_text(encoding="utf-8"))
    raw["session_logging"] = {"enabled": True, "save_dir": str(save_dir)}
    config_file.write_text(tomli_w.dumps(raw), encoding="utf-8")
    return save_dir


@pytest.fixture
def saved_session(
    config_dir: Path, session_save_dir: Path, tmp_path: Path
) -> tuple[str, Path]:
    raw = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
    write_historical_session(
        config=VibeConfigSchema.model_validate(raw),
        session_id=_SAVED_ID,
        cwd=tmp_path,
        messages=[
            LLMMessage(role=Role.user, content="hello"),
            LLMMessage(role=Role.assistant, content="hi there"),
        ],
    )
    return _SAVED_ID, session_save_dir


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


def _assert_lease_released(save_dir: Path, session_id: str) -> None:
    lease = SessionLease(save_dir, session_id)
    lease.acquire()
    lease.release()


def _assert_lease_busy(save_dir: Path, session_id: str) -> None:
    with pytest.raises(HarnessSessionBusyError):
        SessionLease(save_dir, session_id).acquire()


@pytest.mark.asyncio
async def test_new_session_closes_and_unregisters_on_trust_meta_failure(
    tmp_path: Path,
    session_save_dir: Path,
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, _ = agent_and_client
    closed: list[str] = []
    opened: list[str] = []
    original_close = AcpSession.close

    async def spy_close(self: AcpSession) -> None:
        closed.append(self.id)
        await original_close(self)

    async def fail_trust_meta(session: AcpSession, _cwd: str) -> dict[str, Any]:
        opened.append(session.id)
        _assert_lease_busy(session_save_dir, session.id)
        raise RuntimeError("trust check failed")

    monkeypatch.setattr(AcpSession, "close", spy_close)
    monkeypatch.setattr(agent, "_trust_meta", fail_trust_meta)

    with pytest.raises(RuntimeError, match="trust check failed"):
        await agent._new_session(str(tmp_path), None, None)

    assert len(opened) == 1
    assert closed == opened
    assert agent.sessions == {}
    _assert_lease_released(session_save_dir, opened[0])


@pytest.mark.asyncio
async def test_load_session_closes_and_unregisters_on_history_failure(
    tmp_path: Path,
    saved_session: tuple[str, Path],
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id, save_dir = saved_session
    agent, _ = agent_and_client
    closed: list[str] = []
    lease_ids: list[str] = []
    original_close = AcpSession.close

    async def spy_close(self: AcpSession) -> None:
        closed.append(self.id)
        await original_close(self)

    async def fail_history(session: AcpSession) -> None:
        lease_ids.append(session.app_server.session_id)
        _assert_lease_busy(save_dir, session.app_server.session_id)
        raise RuntimeError("history load failed")

    monkeypatch.setattr(AcpSession, "close", spy_close)
    monkeypatch.setattr(agent, "_load_complete_history", fail_history)

    with pytest.raises(RuntimeError, match="history load failed"):
        await agent._load_session(str(tmp_path), session_id, None, None)

    assert closed == [session_id]
    assert session_id not in agent.sessions
    assert len(lease_ids) == 1
    _assert_lease_released(save_dir, lease_ids[0])


@pytest.mark.asyncio
async def test_load_session_closes_and_unregisters_on_replay_update_failure(
    tmp_path: Path,
    saved_session: tuple[str, Path],
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id, save_dir = saved_session
    agent, client = agent_and_client
    closed: list[str] = []
    lease_ids: list[str] = []
    original_close = AcpSession.close

    async def spy_close(self: AcpSession) -> None:
        closed.append(self.id)
        await original_close(self)

    async def fail_update(*_args: Any, **_kwargs: Any) -> None:
        live = agent.sessions[session_id]
        lease_ids.append(live.app_server.session_id)
        _assert_lease_busy(save_dir, live.app_server.session_id)
        raise RuntimeError("client update failed")

    monkeypatch.setattr(AcpSession, "close", spy_close)
    monkeypatch.setattr(client, "session_update", fail_update)

    with pytest.raises(RuntimeError, match="client update failed"):
        await agent._load_session(str(tmp_path), session_id, None, None)

    assert closed == [session_id]
    assert session_id not in agent.sessions
    assert len(lease_ids) == 1
    _assert_lease_released(save_dir, lease_ids[0])


@pytest.mark.asyncio
async def test_resume_session_closes_and_unregisters_on_trust_meta_failure(
    tmp_path: Path,
    saved_session: tuple[str, Path],
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id, save_dir = saved_session
    agent, _ = agent_and_client
    closed: list[str] = []
    lease_ids: list[str] = []
    original_close = AcpSession.close

    async def spy_close(self: AcpSession) -> None:
        closed.append(self.id)
        await original_close(self)

    async def fail_trust_meta(session: AcpSession, _cwd: str) -> dict[str, Any]:
        lease_ids.append(session.app_server.session_id)
        _assert_lease_busy(save_dir, session.app_server.session_id)
        raise RuntimeError("resume trust check failed")

    monkeypatch.setattr(AcpSession, "close", spy_close)
    monkeypatch.setattr(agent, "_trust_meta", fail_trust_meta)

    with pytest.raises(RuntimeError, match="resume trust check failed"):
        await agent._resume_session(session_id, str(tmp_path), None, None)

    assert closed == [session_id]
    assert session_id not in agent.sessions
    assert len(lease_ids) == 1
    _assert_lease_released(save_dir, lease_ids[0])


@pytest.mark.asyncio
async def test_new_session_closes_and_unregisters_on_cancellation(
    tmp_path: Path,
    session_save_dir: Path,
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, _ = agent_and_client
    entered_trust_meta = asyncio.Event()
    opened: list[str] = []
    closed: list[str] = []
    original_close = AcpSession.close

    async def spy_close(self: AcpSession) -> None:
        closed.append(self.id)
        await original_close(self)

    async def stalled_trust_meta(session: AcpSession, _cwd: str) -> dict[str, Any]:
        opened.append(session.id)
        _assert_lease_busy(session_save_dir, session.id)
        entered_trust_meta.set()
        await asyncio.Event().wait()
        return {}

    monkeypatch.setattr(AcpSession, "close", spy_close)
    monkeypatch.setattr(agent, "_trust_meta", stalled_trust_meta)

    task = asyncio.create_task(agent._new_session(str(tmp_path), None, None))
    await asyncio.wait_for(entered_trust_meta.wait(), timeout=10)
    assert opened[0] in agent.sessions

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert closed == opened
    assert agent.sessions == {}
    _assert_lease_released(session_save_dir, opened[0])


@pytest.mark.asyncio
async def test_failed_abort_close_keeps_session_tracked_and_preserves_error(
    tmp_path: Path,
    session_save_dir: Path,
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, _ = agent_and_client
    opened: list[str] = []
    close_attempts = 0
    original_close = AcpSession.close

    async def flaky_close(self: AcpSession) -> None:
        nonlocal close_attempts
        close_attempts += 1
        if close_attempts == 1:
            raise RuntimeError("transient close failure")
        await original_close(self)

    async def fail_trust_meta(session: AcpSession, _cwd: str) -> dict[str, Any]:
        opened.append(session.id)
        raise ValueError("original open error")

    monkeypatch.setattr(AcpSession, "close", flaky_close)
    monkeypatch.setattr(agent, "_trust_meta", fail_trust_meta)

    with pytest.raises(ValueError, match="original open error"):
        await agent._new_session(str(tmp_path), None, None)

    assert close_attempts == 1
    assert opened[0] in agent.sessions

    await agent.close()
    assert close_attempts == 2
    assert agent.sessions == {}
    _assert_lease_released(session_save_dir, opened[0])


@pytest.mark.asyncio
async def test_load_session_does_not_close_already_open_session_on_failure(
    tmp_path: Path,
    session_save_dir: Path,
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, _ = agent_and_client
    response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    session = agent.sessions[response.session_id]

    async def fail_history(_session: AcpSession) -> None:
        raise RuntimeError("reload history failed")

    monkeypatch.setattr(agent, "_load_complete_history", fail_history)

    with pytest.raises(RuntimeError, match="reload history failed"):
        await agent._load_session(str(tmp_path), response.session_id, None, None)

    assert agent.sessions.get(response.session_id) is session
    assert not session.closing
    _assert_lease_busy(session_save_dir, response.session_id)


@pytest.mark.asyncio
async def test_wait_for_model_catalog_exception_succeeds_without_closing(
    tmp_path: Path,
    session_save_dir: Path,
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, _ = agent_and_client

    async def fail_wait_until_ready(
        self: RuntimeResource, *, model_catalog: bool = False
    ) -> None:
        del self, model_catalog
        raise RuntimeError("catalog fetch timed out")

    monkeypatch.setattr(RuntimeResource, "wait_until_ready", fail_wait_until_ready)

    response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])

    assert response.session_id in agent.sessions
    assert not agent.sessions[response.session_id].closing
    _assert_lease_busy(session_save_dir, response.session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("second_call", ["load", "resume"])
async def test_concurrent_load_or_resume_does_not_get_closed_by_failed_first_open(
    tmp_path: Path,
    saved_session: tuple[str, Path],
    agent_and_client: tuple[VibeAcpAgent, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
    second_call: str,
) -> None:
    session_id, save_dir = saved_session
    agent, _ = agent_and_client
    entered_post_create = asyncio.Event()
    release_first = asyncio.Event()
    first_sessions: list[AcpSession] = []
    original_load_history = agent._load_complete_history

    async def fail_first_history(session: AcpSession) -> None:
        if not first_sessions:
            first_sessions.append(session)
            entered_post_create.set()
            await release_first.wait()
            raise RuntimeError("first open history failed")
        await original_load_history(session)

    monkeypatch.setattr(agent, "_load_complete_history", fail_first_history)

    first = asyncio.create_task(
        agent._load_session(str(tmp_path), session_id, None, None)
    )
    await asyncio.wait_for(entered_post_create.wait(), timeout=10)
    assert session_id in agent.sessions

    second: asyncio.Task[Any]
    if second_call == "load":
        second = asyncio.create_task(
            agent._load_session(str(tmp_path), session_id, None, None)
        )
    else:
        second = asyncio.create_task(
            agent._resume_session(session_id, str(tmp_path), None, None)
        )

    # Give the concurrent request turns to run; it must wait until the first
    # open either succeeds or aborts instead of reusing the unfinalized session.
    for _ in range(5):
        await asyncio.sleep(0)
    assert not second.done()

    release_first.set()
    with pytest.raises(RuntimeError, match="first open history failed"):
        await first

    await asyncio.wait_for(second, timeout=10)
    live = agent.sessions.get(session_id)
    assert live is not None
    assert live is not first_sessions[0]
    assert not live.closing
    _assert_lease_busy(save_dir, live.app_server.session_id)
