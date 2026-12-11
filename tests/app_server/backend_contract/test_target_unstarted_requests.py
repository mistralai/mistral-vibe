"""Requests before a Session's first prompt start nothing on the target runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
from mistralai.vibe.harness.app_server.session.local import LocalManagerAttachment
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    stop_session,
    until_idle,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server._target_session_store import TargetSessionStore
from vibe.app_server._target_session_transport import TargetSessionApiTransport
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    AppServerResponseError,
    ClientCapabilities,
    ConfigReadParams,
    ConfigReadResponse,
    PluginInfoParams,
    PluginInfoResponse,
    ProtocolErrorCode,
    SessionCompactParams,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    TurnInterruptParams,
    TurnStartParams,
    TurnSteerParams,
)

pytestmark = pytest.mark.one_path


@pytest.fixture(params=["false", "true"], ids=["local", "target"])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", request.param)
    return request.param


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@pytest_asyncio.fixture
async def client(
    runtime: str,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
):
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def session_id(client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    return started.state.session.id


def _saved(tmp_path: Path, session_id: str) -> bool:
    return (tmp_path / "sessions" / "unified" / session_id).exists()


async def _refusal(
    client: AppServerClient, method: str, params: ProtocolModel
) -> tuple[ProtocolErrorCode, str]:
    with pytest.raises(AppServerResponseError) as raised:
        await client.request(method, params)
    error = raised.value.error
    return error.code, error.message


async def _outcome(
    client: AppServerClient, method: str, params: ProtocolModel
) -> tuple[ProtocolErrorCode, str] | None:
    try:
        await client.request(method, params)
    except AppServerResponseError as exc:
        return exc.error.code, exc.error.message
    return None


async def _then_a_first_prompt_runs(
    client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await client.request(
        "turn/start",
        TurnStartParams(session_id=session_id, message=[TextContentBlock(text="hi")]),
    )
    await until_idle(client, session_id)
    assert "Done" in (await read_session(client, session_id)).model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_model_catalog", [False, True])
async def test_config_read_before_the_first_prompt_starts_nothing(
    refresh_model_catalog: bool,
    client: AppServerClient,
    session_id: str,
    tmp_path: Path,
) -> None:
    # Do
    read = ConfigReadResponse.model_validate(
        await client.request(
            "config/read",
            ConfigReadParams(
                session_id=session_id, refresh_model_catalog=refresh_model_catalog
            ),
        )
    )
    await stop_session(client, session_id)

    # Assert
    assert read.config.active_model.name
    assert not _saved(tmp_path, session_id)


@pytest.mark.asyncio
async def test_plugin_info_before_the_first_prompt_answers_and_starts_nothing(
    client: AppServerClient, session_id: str, workspace: Path, tmp_path: Path
) -> None:
    # Do
    info = PluginInfoResponse.model_validate(
        await client.request("plugin/info", PluginInfoParams(session_id=session_id))
    ).info
    await stop_session(client, session_id)

    # Assert
    assert info.workdir == str(workspace.resolve())
    assert not _saved(tmp_path, session_id)


@pytest.mark.asyncio
async def test_compact_before_the_first_prompt_is_refused_as_on_local_and_starts_nothing(
    client: AppServerClient, session_id: str, tmp_path: Path, target_model: respx.Route
) -> None:
    # Do
    refusal = await _refusal(
        client, "session/compact", SessionCompactParams(session_id=session_id)
    )
    await stop_session(client, session_id)

    # Assert
    assert refusal == (
        ProtocolErrorCode.INTERNAL_ERROR,
        "The compact method is not implemented yet.",
    )
    assert len(target_model.calls) == 0
    assert not _saved(tmp_path, session_id)


@pytest.mark.asyncio
async def test_interrupt_before_the_first_prompt_finds_no_turn_and_starts_nothing(
    client: AppServerClient, session_id: str, tmp_path: Path
) -> None:
    # Do
    refusal = await _refusal(
        client,
        "turn/interrupt",
        TurnInterruptParams(session_id=session_id, expected_turn_id="turn-1"),
    )
    await stop_session(client, session_id)

    # Assert
    assert refusal == (ProtocolErrorCode.CONFLICT, "No active turn")
    assert not _saved(tmp_path, session_id)


@pytest.mark.asyncio
async def test_a_steer_before_the_first_prompt_finds_no_turn_and_starts_nothing(
    client: AppServerClient, session_id: str, tmp_path: Path
) -> None:
    # Do
    refusal = await _refusal(
        client,
        "turn/steer",
        TurnSteerParams(
            session_id=session_id,
            expected_turn_id="turn-1",
            message=[TextContentBlock(text="follow-up")],
        ),
    )
    await stop_session(client, session_id)

    # Assert
    assert refusal == (ProtocolErrorCode.CONFLICT, "No active turn")
    assert not _saved(tmp_path, session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_name", ["plugin/info", "turn/interrupt", "session/compact", "turn/steer"]
)
async def test_a_first_prompt_runs_after_a_request_that_started_nothing(
    request_name: str,
    client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    params = {
        "plugin/info": PluginInfoParams(session_id=session_id),
        "turn/interrupt": TurnInterruptParams(
            session_id=session_id, expected_turn_id="turn-1"
        ),
        "session/compact": SessionCompactParams(session_id=session_id),
        "turn/steer": TurnSteerParams(
            session_id=session_id,
            expected_turn_id="turn-1",
            message=[TextContentBlock(text="follow-up")],
        ),
    }[request_name]
    try:
        await client.request(request_name, params)
    except AppServerResponseError:
        pass

    # Do / Assert
    await _then_a_first_prompt_runs(
        client, session_id, target_model, backend_contract_mistral_response
    )


@pytest.mark.asyncio
async def test_plugin_info_still_answers_once_the_session_has_started(
    client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    await _then_a_first_prompt_runs(
        client, session_id, target_model, backend_contract_mistral_response
    )

    # Do
    info = PluginInfoResponse.model_validate(
        await client.request("plugin/info", PluginInfoParams(session_id=session_id))
    ).info

    # Assert
    assert info.workdir == str(workspace.resolve())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_name", ["turn/interrupt", "turn/steer", "session/compact"]
)
@pytest.mark.parametrize("held_step", ["capabilities", "start"])
async def test_a_request_sent_while_the_first_prompt_starts_the_session_waits_for_it(
    request_name: str,
    held_step: str,
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
    client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare: the first prompt held in the runtime, before or inside the start
    if runtime != "true":
        pytest.skip("only the target runtime starts a Session lazily")
    entered, release = asyncio.Event(), asyncio.Event()
    start = TargetSessionStore._start

    async def held_push(self: TargetRuntimeSession) -> None:
        entered.set()
        await release.wait()

    async def held_start(
        self: TargetSessionStore,
        attachment: LocalManagerAttachment,
        session: TargetRuntimeSession,
        transport: TargetSessionApiTransport,
        *,
        opened_in: Path,
        opened_instructions: str,
    ) -> str:
        entered.set()
        await release.wait()
        return await start(
            self,
            attachment,
            session,
            transport,
            opened_in=opened_in,
            opened_instructions=opened_instructions,
        )

    if held_step == "capabilities":
        monkeypatch.setattr(TargetRuntimeSession, "push_mcp_capabilities", held_push)
    else:
        monkeypatch.setattr(TargetSessionStore, "_start", held_start)
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    session_id = started.state.session.id

    model_reached, model_release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        return_value=backend_contract_gated_mistral_response(
            "Done", started=model_reached, release=model_release
        )
    )
    first_prompt = asyncio.create_task(
        client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="hi")]
            ),
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    params = {
        "turn/interrupt": TurnInterruptParams(
            session_id=session_id, expected_turn_id="turn-1"
        ),
        "turn/steer": TurnSteerParams(
            session_id=session_id,
            expected_turn_id="turn-1",
            message=[TextContentBlock(text="follow-up")],
        ),
        "session/compact": SessionCompactParams(session_id=session_id),
    }[request_name]

    # Do
    other = asyncio.create_task(_outcome(client, request_name, params))
    await asyncio.sleep(0.3)
    answered_early = other.done()
    release.set()
    await asyncio.wait_for(first_prompt, timeout=5)
    await asyncio.wait_for(model_reached.wait(), timeout=5)
    outcome = await asyncio.wait_for(other, timeout=5)

    # Assert: the request reached the started Session, which refuses it as it
    # refuses any request that finds a Turn running (not as an unstarted one)
    assert not answered_early
    assert (
        outcome
        == {
            "turn/interrupt": (ProtocolErrorCode.STALE_TURN, "No matching active turn"),
            "turn/steer": (ProtocolErrorCode.STALE_TURN, "No matching active turn"),
            "session/compact": (
                ProtocolErrorCode.CONFLICT,
                "The local Session cannot compact while a Turn or a compaction runs",
            ),
        }[request_name]
    )
    assert _saved(tmp_path, session_id)
    model_release.set()
    await stop_session(client, session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_name", "refusal"),
    [
        ("turn/interrupt", (ProtocolErrorCode.CONFLICT, "No active turn")),
        ("turn/steer", (ProtocolErrorCode.CONFLICT, "No active turn")),
        (
            "session/compact",
            (
                ProtocolErrorCode.INTERNAL_ERROR,
                "The compact method is not implemented yet.",
            ),
        ),
    ],
)
async def test_a_request_waiting_for_a_first_prompt_that_fails_is_answered_as_unstarted(
    request_name: str,
    refusal: tuple[ProtocolErrorCode, str],
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
    client: AppServerClient,
    session_id: str,
    tmp_path: Path,
) -> None:
    # Prepare: a first prompt that fails before the runtime holds the Session
    if runtime != "true":
        pytest.skip("only the target runtime starts a Session lazily")
    entered, release = asyncio.Event(), asyncio.Event()

    async def failing_push(self: TargetRuntimeSession) -> None:
        entered.set()
        await release.wait()
        raise RuntimeError("capability push failed")

    monkeypatch.setattr(TargetRuntimeSession, "push_mcp_capabilities", failing_push)
    first_prompt = asyncio.create_task(
        client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="hi")]
            ),
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    params = {
        "turn/interrupt": TurnInterruptParams(
            session_id=session_id, expected_turn_id="turn-1"
        ),
        "turn/steer": TurnSteerParams(
            session_id=session_id,
            expected_turn_id="turn-1",
            message=[TextContentBlock(text="follow-up")],
        ),
        "session/compact": SessionCompactParams(session_id=session_id),
    }[request_name]

    # Do
    other = asyncio.create_task(_refusal(client, request_name, params))
    await asyncio.sleep(0.3)
    answered_early = other.done()
    release.set()
    await asyncio.gather(first_prompt, return_exceptions=True)
    answer = await asyncio.wait_for(other, timeout=5)
    await stop_session(client, session_id)

    # Assert
    assert not answered_early
    assert answer == refusal
    assert not _saved(tmp_path, session_id)
