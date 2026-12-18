"""Which runtime a stored Session reopens on.

Sessions on the target runtime are covered by ``test_target_runtime.py``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    refused,
    stop_session,
    until_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime_host import stored_runtime_type
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    TARGET_RUNTIME_UNSUPPORTED,
)
from vibe.app_server._session_capabilities import LOCAL_SESSION_CAPABILITIES
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    LoopsCreateParams,
    ProtocolErrorCode,
    SessionContinueParams,
    SessionForkParams,
    SessionHistoryClearParams,
    SessionHistoryClearResponse,
    SessionOptions,
    SessionResumeParams,
    SessionResumeResponse,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = [
    pytest.mark.both_paths,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"

type _Open = Callable[[AppServerClient, str, Path], Awaitable[object]]


@asynccontextmanager
async def _client(process_services: ProcessServices) -> AsyncIterator[AppServerClient]:
    """A client of a new app server."""
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> None:
    await client.request(
        "turn/start",
        TurnStartParams(session_id=session_id, message=[TextContentBlock(text=text)]),
    )
    await until_idle(client, session_id)


def _meta_path(tmp_path: Path, session_id: str) -> Path:
    return tmp_path / "sessions" / "unified" / session_id / "meta.json"


def _runtime(tmp_path: Path, session_id: str) -> object:
    return json.loads(_meta_path(tmp_path, session_id).read_text()).get("runtime")


def _update_meta(tmp_path: Path, session_id: str, **fields: Any) -> None:
    path = _meta_path(tmp_path, session_id)
    metadata = {**json.loads(path.read_text()), **fields}
    path.write_text(json.dumps({k: v for k, v in metadata.items() if v is not None}))


async def _resume(client: AppServerClient, session_id: str, _cwd: Path) -> object:
    return await client.request(
        "session/resume", SessionResumeParams(session_id=session_id)
    )


async def _continue(client: AppServerClient, _session_id: str, cwd: Path) -> object:
    return await client.request(
        "session/continue",
        SessionContinueParams(agent_config=AgentConfig(cwd=str(cwd))),
    )


async def _fork(client: AppServerClient, session_id: str, _cwd: Path) -> object:
    return await client.request(
        "session/fork", SessionForkParams(source_session_id=session_id)
    )


_OPENS = [
    pytest.param(_resume, id="resume"),
    pytest.param(_continue, id="continue"),
    pytest.param(_fork, id="fork"),
]


@pytest.fixture
def model(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("Done")
    )


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    return project


@pytest_asyncio.fixture
async def local_session(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    model: None,
) -> str:
    """A Session the local runtime saved, with the opt-in off."""
    monkeypatch.delenv(_OPT_IN, raising=False)
    async with _client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(cwd))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(client, session_id, "persist me")
        await stop_session(client, session_id)
    return session_id


@pytest.mark.asyncio
async def test_a_local_session_reports_that_it_supports_everything(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    model: None,
) -> None:
    # Prepare
    monkeypatch.delenv(_OPT_IN, raising=False)

    # Do
    async with _client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(cwd))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(client, session_id, "hi")
        await client.request(
            "loops/create",
            LoopsCreateParams(session_id=session_id, interval="30s", prompt="again"),
        )
        read = await read_session(client, session_id)
        await stop_session(client, session_id)
    async with _client(process_services) as client:
        closed = await read_session(client, session_id)

    # Assert
    assert started.state.session.capabilities == LOCAL_SESSION_CAPABILITIES
    assert read.state.session.capabilities == LOCAL_SESSION_CAPABILITIES
    assert closed.state.session.capabilities == LOCAL_SESSION_CAPABILITIES


@pytest.mark.asyncio
@pytest.mark.parametrize("open_session", _OPENS)
async def test_a_local_session_stays_local_with_the_opt_in_on(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    local_session: str,
    open_session: _Open,
) -> None:
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")

    # Do
    async with _client(process_services) as client:
        await open_session(client, local_session, cwd)

    # Assert
    assert _runtime(tmp_path, local_session) == "local"


@pytest.mark.asyncio
async def test_clearing_a_local_session_with_the_opt_in_on_stays_local(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    local_session: str,
) -> None:
    """Clearing replaces the Session with a new one, on its source's runtime."""
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")

    async with _client(process_services) as client:
        await _resume(client, local_session, tmp_path)

        # Do
        cleared = SessionHistoryClearResponse.model_validate(
            await client.request(
                "session/history/clear",
                SessionHistoryClearParams(session_id=local_session),
            )
        )
        cleared_id = cleared.state.session.id
        await _run_turn(client, cleared_id, "after clear")

    # Assert
    assert cleared_id != local_session
    assert _runtime(tmp_path, cleared_id) == "local"


@pytest.mark.asyncio
@pytest.mark.parametrize("open_session", _OPENS)
async def test_a_session_on_a_runtime_this_build_does_not_know_is_refused(
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    local_session: str,
    open_session: _Open,
) -> None:
    """Refused, with ``meta.json`` untouched, even beside a field it cannot read."""
    # Prepare
    _update_meta(tmp_path, local_session, runtime="cloud", title=["not", "a", "title"])
    before = _meta_path(tmp_path, local_session).read_bytes()

    # Do
    async with _client(process_services) as client:
        error = await refused(open_session(client, local_session, cwd))

    # Assert
    assert error.code == ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}
    assert _meta_path(tmp_path, local_session).read_bytes() == before


@pytest.mark.asyncio
async def test_a_session_saved_without_a_runtime_opens_as_local(
    process_services: ProcessServices, tmp_path: Path, local_session: str
) -> None:
    # Prepare
    _update_meta(tmp_path, local_session, runtime=None)

    # Do
    async with _client(process_services) as client:
        await _resume(client, local_session, tmp_path)
        await _run_turn(client, local_session, "after the upgrade")

    # Assert
    assert _runtime(tmp_path, local_session) == "local"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content", ["{not json", "[]"], ids=["invalid json", "json array"]
)
async def test_a_session_whose_meta_json_is_not_an_object_opens_as_local(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    local_session: str,
    content: str,
) -> None:
    """Unreadable metadata names no runtime, so the Session opens as local."""
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")
    _meta_path(tmp_path, local_session).write_text(content)

    # Do
    async with _client(process_services) as client:
        resumed = SessionResumeResponse.model_validate(
            await _resume(client, local_session, tmp_path)
        )
        await _run_turn(client, local_session, "after the damage")

    # Assert
    assert resumed.state.session.id == local_session
    assert _runtime(tmp_path, local_session) == "local"


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_by_target", [True, False], ids=["target", "local"])
async def test_a_session_with_unreadable_meta_json_keeps_the_runtime_that_saved_it(
    tmp_path: Path, saved_by_target: bool
) -> None:
    # Prepare
    folder = tmp_path / "session-1"
    folder.mkdir()
    (folder / "meta.json").write_text("{not json")
    if saved_by_target:
        (folder / TARGET_JOURNAL).parent.mkdir()
        (folder / TARGET_JOURNAL).write_text("{}")

    # Do
    runtime = await stored_runtime_type(folder)

    # Assert
    assert runtime == ("target" if saved_by_target else "local")
