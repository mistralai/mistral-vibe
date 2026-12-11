"""Starting a Session under an ID its caller picks, on both runtimes.

A launcher names the Session it starts so it can resume it later. Each check
runs in a new app server, as a new Vibe process would.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    refused,
    stop_session,
    until_idle,
)
from vibe.app_server import _unified_harness_backend_adapter
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    ProtocolErrorCode,
    SessionOptions,
    SessionResumeParams,
    SessionResumeResponse,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config", "model"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"
_SESSION_ID = "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a"
_OTHER_SESSION_ID = "7e1d2c3b-4a5f-4b6c-8d7e-9f0a1b2c3d4e"
_RUNTIMES = pytest.mark.parametrize("target", [True, False], ids=["target", "local"])


@pytest.fixture
def model(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
) -> None:
    target_model.mock(
        side_effect=lambda _request: backend_contract_mistral_response("Done")
    )


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    return project


@asynccontextmanager
async def _client(process_services: ProcessServices) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


def _runtime(monkeypatch: pytest.MonkeyPatch, *, target: bool) -> None:
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    else:
        monkeypatch.delenv(_OPT_IN, raising=False)


def _start(cwd: Path, session_id: str) -> SessionStartParams:
    return SessionStartParams(
        agent_config=AgentConfig(cwd=str(cwd)), session_id=session_id
    )


async def _started(client: AppServerClient, cwd: Path, session_id: str) -> str:
    started = SessionStartResponse.model_validate(
        await client.request("session/start", _start(cwd, session_id))
    )
    return started.state.session.id


async def _save(client: AppServerClient, session_id: str) -> None:
    await client.request(
        "turn/start",
        TurnStartParams(
            session_id=session_id, message=[TextContentBlock(text="persist me")]
        ),
    )
    await until_idle(client, session_id)
    await stop_session(client, session_id)


@pytest.mark.asyncio
@_RUNTIMES
async def test_a_session_started_under_a_given_id_resumes_by_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    """The launcher's flow: start under its own ID, then resume by that ID."""
    # Prepare
    _runtime(monkeypatch, target=target)

    # Do
    async with _client(process_services) as client:
        started = await _started(client, cwd, _SESSION_ID.upper())
        await _save(client, started)
    async with _client(process_services) as client:
        resumed = SessionResumeResponse.model_validate(
            await client.request(
                "session/resume", SessionResumeParams(session_id=_SESSION_ID)
            )
        )

    # Assert
    assert started == _SESSION_ID
    assert resumed.state.session.id == _SESSION_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_on_target", [True, False], ids=["target", "local"])
@pytest.mark.parametrize("start_on_target", [True, False], ids=["target", "local"])
async def test_a_start_under_the_id_of_a_saved_session_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    saved_on_target: bool,
    start_on_target: bool,
) -> None:
    """A saved Session's ID is taken on both runtimes; the Session keeps it."""
    # Prepare
    _runtime(monkeypatch, target=saved_on_target)
    async with _client(process_services) as client:
        await _save(client, await _started(client, cwd, _SESSION_ID))
    _runtime(monkeypatch, target=start_on_target)

    # Do
    async with _client(process_services) as client:
        error = await refused(client.request("session/start", _start(cwd, _SESSION_ID)))
        resumed = SessionResumeResponse.model_validate(
            await client.request(
                "session/resume", SessionResumeParams(session_id=_SESSION_ID)
            )
        )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.message == f"Session already exists: {_SESSION_ID}"
    assert resumed.state.session.id == _SESSION_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_on_target", [True, False], ids=["target", "local"])
@pytest.mark.parametrize("start_on_target", [True, False], ids=["target", "local"])
async def test_a_session_saved_after_the_start_checked_its_id_is_still_refused(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    saved_on_target: bool,
    start_on_target: bool,
) -> None:
    """The runtime checks again under the lease, for a holder that saved it since."""
    # Prepare
    _runtime(monkeypatch, target=saved_on_target)
    async with _client(process_services) as client:
        await _save(client, await _started(client, cwd, _SESSION_ID))
    _runtime(monkeypatch, target=start_on_target)
    monkeypatch.setattr(
        _unified_harness_backend_adapter, "session_folder_exists", lambda *_: False
    )

    # Do
    async with _client(process_services) as client:
        error = await refused(client.request("session/start", _start(cwd, _SESSION_ID)))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.message == f"Session already exists: {_SESSION_ID}"


@pytest.mark.asyncio
@pytest.mark.parametrize("first_on_target", [True, False], ids=["target", "local"])
@pytest.mark.parametrize("again_on_target", [True, False], ids=["target", "local"])
async def test_the_id_of_a_session_closed_before_it_was_saved_starts_again(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    first_on_target: bool,
    again_on_target: bool,
) -> None:
    """A launcher whose Session closed unsaved relaunches under the same ID."""
    # Prepare
    _runtime(monkeypatch, target=first_on_target)
    async with _client(process_services) as client:
        await stop_session(client, await _started(client, cwd, _SESSION_ID))
    _runtime(monkeypatch, target=again_on_target)

    # Do
    async with _client(process_services) as client:
        started = await _started(client, cwd, _SESSION_ID)

    # Assert
    assert started == _SESSION_ID


@pytest.mark.asyncio
@_RUNTIMES
async def test_a_start_under_the_id_of_a_leftover_session_folder_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    target: bool,
) -> None:
    """Both runtimes refuse a folder neither saved, rather than write into it."""
    # Prepare
    _runtime(monkeypatch, target=target)
    async with _client(process_services) as client:
        await _save(client, await _started(client, cwd, _OTHER_SESSION_ID))
    (sessions,) = {
        path.parent
        for path in tmp_path.rglob(_OTHER_SESSION_ID)
        if path.parent.name == "unified"
    }
    leftover = sessions / _SESSION_ID
    leftover.mkdir()
    (leftover / "stray").write_text("", encoding="utf-8")

    # Do
    async with _client(process_services) as client:
        error = await refused(client.request("session/start", _start(cwd, _SESSION_ID)))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.message == f"Session already exists: {_SESSION_ID}"
    assert [path.name for path in leftover.iterdir()] == ["stray"]


@pytest.mark.asyncio
@_RUNTIMES
async def test_a_start_under_the_id_of_a_session_open_elsewhere_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    """A Session open in another app server holds its ID before it is saved."""
    # Prepare
    _runtime(monkeypatch, target=target)
    async with _client(process_services) as holder:
        await _started(holder, cwd, _SESSION_ID)

        # Do
        async with _client(process_services) as client:
            error = await refused(
                client.request("session/start", _start(cwd, _SESSION_ID))
            )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.message == f"Session is already open: {_SESSION_ID}"


@pytest.mark.asyncio
async def test_a_start_under_an_id_that_is_not_a_uuid_is_refused(
    process_services: ProcessServices, cwd: Path
) -> None:
    """Only a UUID names a new Session, so its short ID reads as any other's."""
    # Do
    async with _client(process_services) as client:
        error = await refused(
            client.request(
                "session/start",
                {"agentConfig": {"cwd": str(cwd)}, "sessionId": "my-session"},
            )
        )

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
