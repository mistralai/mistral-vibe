"""A client's commands on a target runtime Session (the opt-in is on)."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, nullcontext, suppress
import json
from pathlib import Path
import sys
import threading
import tomllib
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
import uuid

import httpx
from mistralai.vibe.harness.app_server.session import procedures as target_procedures
from mistralai.vibe.harness.app_server.session.models import PageRequest
from mistralai.vibe.harness.app_server.session.transport import (
    SessionConfigRejectedError,
)
from mistralai.vibe.harness.runtime.agents.control_plane import (
    SESSION_IN_USE,
    SessionControlPlaneError,
)
import pytest
import pytest_asyncio
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    add_alternate_model,
    connect_backend_contract_client,
    read_session,
    refused,
    stop_session,
    until_idle,
)
from vibe.app_server import (
    _session_api_commands,
    _target_session_pins,
    _target_session_store,
)
from vibe.app_server._config_writer import SessionConfigWriter
from vibe.app_server._patch import apply_json_patch
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime_host_port import TARGET_RUNTIME_UNSUPPORTED
from vibe.app_server._session_api_path import SessionApiPath
from vibe.app_server._session_api_streams import SessionApiStreams
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server._target_session_transport import TargetSessionApiTransport
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    CompletedEffectState,
    FailedEffectState,
    ImageAttachment,
    ImageContentBlock,
    InlineImageSource,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicMessageEntry,
    PublicTurnStopReason,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    NOTHING_TO_RETRY_REASON,
    AgentConfig,
    AgentSwitchParams,
    ApprovalPolicySwitchParams,
    BackgroundProcessOutputAvailableResponse,
    BackgroundProcessOutputParams,
    BackgroundProcessStopParams,
    BackgroundProcessStopResponse,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResult,
    CallbackResultParams,
    ClientCapabilities,
    ClientInfo,
    ConfigReadParams,
    ConfigReadResponse,
    ConfigWriteOpWire,
    ConfigWriteParams,
    ConfigWriteResponse,
    ContextInjectParams,
    HistoryEntryUpdatedParams,
    ModelConfigWriteParams,
    NewWorktreeInput,
    Notification,
    ProtocolErrorCode,
    ProtocolModel,
    RuntimeMutationResponse,
    RuntimeMutationStatus,
    RuntimeReadParams,
    RuntimeReadResponse,
    RuntimeSnapshot,
    ServerRequest,
    SessionArchiveParams,
    SessionCompactParams,
    SessionDeleteParams,
    SessionForkParams,
    SessionHistoryClearParams,
    SessionHistoryListParams,
    SessionMoveParams,
    SessionMoveToNoProject,
    SessionOptions,
    SessionPinParams,
    SessionPinResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionRewindParams,
    SessionRewindReadParams,
    SessionSettingsUpdateParams,
    SessionShellCommandParams,
    SessionStartParams,
    SessionStartResponse,
    SessionTitleUpdateParams,
    TurnEnqueueParams,
    TurnEnqueueResponse,
    TurnInterruptParams,
    TurnRetryParams,
    TurnRetryResponse,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
)
from vibe.core.trusted_folders import trusted_folders_manager
from vibe.utils import api_keys
from vibe.utils.retry_prompt import build_retry_prompt

pytestmark = pytest.mark.one_path


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")


@pytest.fixture
def alternate_model(config_dir: Path) -> None:
    """Added before the app server starts, which reads the models then."""
    add_alternate_model(config_dir)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """The folder target Sessions run their tools in."""
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@asynccontextmanager
async def _another_client(
    process_services: ProcessServices,
) -> AsyncIterator[AppServerClient]:
    """A client of a new app server: each one acts as its own Vibe process."""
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
async def vibe_client(
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> AsyncIterator[AppServerClient]:
    async with _another_client(process_services) as client:
        yield client


@pytest_asyncio.fixture
async def session_id(vibe_client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    return started.state.session.id


@pytest.fixture
def session_folder(tmp_path: Path, session_id: str) -> Path:
    return tmp_path / "sessions" / "unified" / session_id


async def _start_turn(
    client: AppServerClient, session_id: str, text: str, key: str | None = None
) -> str:
    started = TurnStartResponse.model_validate(
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                idempotency_key=key,
                message=[TextContentBlock(text=text)],
            ),
        )
    )
    return started.turn.id


async def _run_turn(
    client: AppServerClient, session_id: str, text: str, key: str | None = None
) -> str:
    turn_id = await _start_turn(client, session_id, text, key)
    await until_idle(client, session_id)
    return turn_id


async def _enqueue(
    client: AppServerClient, session_id: str, text: str, *, entry_id: str | None = None
) -> TurnEnqueueResponse:
    message_id = entry_id or str(uuid.uuid4())
    return TurnEnqueueResponse.model_validate(
        await client.request(
            "session/turn/enqueue",
            TurnEnqueueParams.model_validate({
                "sessionId": session_id,
                "idempotencyKey": message_id,
                "entries": [
                    {
                        "role": "user",
                        "entryId": message_id,
                        "content": [{"type": "text", "text": text}],
                    }
                ],
            }),
        )
    )


async def _resume(client: AppServerClient, session_id: str) -> object:
    return await client.request(
        "session/resume", SessionResumeParams(session_id=session_id)
    )


def _meta(session_folder: Path) -> dict[str, Any]:
    return json.loads((session_folder / "meta.json").read_text())


def _texts(read: SessionReadResponse) -> list[str]:
    return [
        block.text
        for entry in read.state.history or []
        for block in getattr(entry, "content", None) or []
        if isinstance(block, TextContentBlock)
    ]


def _approval(session_id: str, callback_id: str, choice: str) -> CallbackResultParams:
    return CallbackResultParams(
        session_id=session_id,
        result=CallbackResult(
            callback_id=callback_id,
            output={"type": "approval", "decision": {"type": choice}},
        ),
    )


def _bash_call(build: Callable[..., httpx.Response], command: str) -> httpx.Response:
    """A model answer that runs ``command``, which the user is asked to approve."""
    return _tool_call(build, "bash", {"command": command})


def _tool_call(
    build: Callable[..., httpx.Response], name: str, arguments: dict[str, Any]
) -> httpx.Response:
    return build(
        "",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    )


async def _run_answering(
    client: AppServerClient, session_id: str, text: str, choice: str
) -> list[str]:
    """Run a Turn, answering each approval with ``choice``; return callback IDs."""
    prompts: list[str] = []
    incoming = client.incoming()

    async def answer() -> None:
        while True:
            request = await _next_message(incoming, ServerRequest, "callback/call")
            callback_id = CallbackCallParams.model_validate(
                request.params
            ).callback.callback_id
            await client.respond(
                request.id, CallbackCallResponse(callback_id=callback_id)
            )
            prompts.append(callback_id)
            await client.request(
                "callback/result", _approval(session_id, callback_id, choice)
            )

    answering = asyncio.create_task(answer())
    try:
        await _run_turn(client, session_id, text)
    finally:
        answering.cancel()
        with suppress(asyncio.CancelledError, TimeoutError):
            await answering
        await incoming.aclose()
    return prompts


async def _next_message[MessageT](
    incoming: AsyncIterator[object], kind: type[MessageT], method: str
) -> MessageT:
    while True:
        message = await asyncio.wait_for(anext(incoming), timeout=10)
        if isinstance(message, kind) and getattr(message, "method", None) == method:
            return message


@pytest_asyncio.fixture
async def waiting_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> AsyncIterator[tuple[str, str]]:
    """The Session's Turn waits for an approval to write ``note.txt``.

    Yields the Turn ID and the approval's callback ID.
    """
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    incoming = vibe_client.incoming()
    try:
        turn_id = await _start_turn(vibe_client, session_id, "write it")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback_id = CallbackCallParams.model_validate(
            request.params
        ).callback.callback_id
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback_id)
        )
        yield turn_id, callback_id
    finally:
        await incoming.aclose()


@pytest_asyncio.fixture
async def finished_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> str:
    """The Session's first Turn, ``hi``, answered ``Done``; returns its ID."""
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    return await _run_turn(vibe_client, session_id, "hi")


@pytest.mark.asyncio
async def test_a_turn_runs_on_the_target_and_saves_the_session(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    assert _texts(await read_session(vibe_client, session_id)) == ["hi", "Hello"]
    assert _meta(session_folder)["runtime"] == "target"
    assert (session_folder / "target" / "session.json").is_file()


@pytest.mark.asyncio
async def test_a_target_session_opened_with_a_client_folder_runs_without_it(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A client that names a folder beside its cwd, as Desktop
        names its attachments folder.
    *Do*: Start a target Session with it and run a Turn.
    *Assert*: The Session opens and runs; the target runtime keeps the
        workspace it was started with, so the folder is not one of its roots.
    """
    attachments = tmp_path / "attachments"
    attachments.mkdir()
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace),
                    workspace_roots=[str(workspace), str(attachments)],
                )
            ),
        )
    )
    session_id = started.state.session.id
    await _run_turn(vibe_client, session_id, "hi")

    assert _texts(await read_session(vibe_client, session_id)) == ["hi", "Hello"]


@pytest.mark.asyncio
async def test_an_interrupted_turn_is_retried(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    interrupted, callback_id = waiting_turn
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "cancel_turn")
    )
    await until_idle(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("recovered"))

    # Do
    retried = TurnRetryResponse.model_validate(
        await vibe_client.request(
            "turn/retry",
            TurnRetryParams(session_id=session_id, expected_turn_id=interrupted),
        )
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert retried.turn.id != interrupted
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    # The retry prompt reaches the model, but is not shown as the user's.
    assert sent[-1] == {"role": "user", "content": build_retry_prompt("")}
    assert _texts(await read_session(vibe_client, session_id)) == [
        "write it",
        "recovered",
    ]


@pytest.mark.asyncio
async def test_a_turn_the_provider_rejected_is_not_retried(
    vibe_client: AppServerClient, session_id: str, target_model: respx.Route
) -> None:
    """The provider refused the request itself, so it would fail the same way."""
    # Prepare
    target_model.mock(return_value=httpx.Response(400, json={"message": "bad request"}))
    failed = await _run_turn(vibe_client, session_id, "hi")

    # Do
    error = await refused(
        vibe_client.request(
            "turn/retry",
            TurnRetryParams(session_id=session_id, expected_turn_id=failed),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"reason": NOTHING_TO_RETRY_REASON}
    assert target_model.call_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
async def test_a_target_session_is_deleted_with_its_folder(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    process_services: ProcessServices,
    closed: bool,
) -> None:
    # Prepare
    assert (session_folder / "target" / "session.json").is_file()
    if closed:
        await stop_session(vibe_client, session_id)
    deleting = _another_client(process_services) if closed else nullcontext(vibe_client)

    # Do
    async with deleting as client:
        await client.request(
            "session/delete", SessionDeleteParams(session_id=session_id)
        )
        error = await refused(_resume(client, session_id))

    # Assert
    assert not session_folder.exists()
    assert error.code is ProtocolErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_a_target_session_left_unused_is_deleted(
    vibe_client: AppServerClient, session_id: str, session_folder: Path
) -> None:
    """The target never started it: there is nothing to delete there."""
    # Do
    await vibe_client.request(
        "session/delete", SessionDeleteParams(session_id=session_id)
    )

    # Assert
    assert not session_folder.exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
@pytest.mark.parametrize("picked", [False, True], ids=["read", "picked"])
async def test_a_target_session_left_unused_saves_nothing(
    vibe_client: AppServerClient, session_id: str, session_folder: Path, picked: bool
) -> None:
    """It starts in the target runtime only on its first command; a model
    picked before it waits in memory for the start.
    """
    # Do
    if picked:
        await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    read = await read_session(vibe_client, session_id)
    await stop_session(vibe_client, session_id)

    # Assert
    assert read.state.session.id == session_id
    assert _texts(read) == []
    assert not session_folder.exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
@pytest.mark.parametrize("session_only", [True, False], ids=["session", "default"])
async def test_a_model_picked_before_the_first_prompt_runs_it(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await vibe_client.request(
        "config/model/write",
        ModelConfigWriteParams(
            session_id=session_id, model_alias="alternate", session_only=session_only
        ),
    )
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    sent = json.loads(target_model.calls.last.request.content)
    assert sent["model"] == "alternate-model"


def _sent_model(target_model: respx.Route) -> str:
    return json.loads(target_model.calls.last.request.content)["model"]


async def _pick_model(
    client: AppServerClient, session_id: str, alias: str, *, session_only: bool
) -> ConfigWriteResponse:
    return ConfigWriteResponse.model_validate(
        await client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session_id, model_alias=alias, session_only=session_only
            ),
        )
    )


_PICK_SCOPES = pytest.mark.parametrize(
    "session_only", [True, False], ids=["session", "default"]
)


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
@_PICK_SCOPES
async def test_a_model_picked_after_a_turn_runs_from_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    picked = await _pick_model(
        vibe_client, session_id, "alternate", session_only=session_only
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
async def test_a_start_whose_record_fails_still_serves_the_next_turns(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target holds the Session once it started: it is not started again."""

    # Prepare
    def failing(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_save_provider", failing
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _run_turn(vibe_client, session_id, "hi")
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert target_model.call_count == 2


@pytest.mark.asyncio
async def test_a_start_cancelled_once_the_target_holds_the_session_saves_its_pins() -> (
    None
):
    """The Session is never started again, so its records are saved all the same."""
    # Prepare
    reached, release = threading.Event(), threading.Event()
    saved = asyncio.Event()
    derived = object()

    def held(*_: object) -> None:
        reached.set()
        release.wait(10)

    async def save_pins(started_on: object) -> None:
        saved.set()

    store = SimpleNamespace(_save_provider=held, _start_records={})
    session = SimpleNamespace(
        session_id="cancelled", provider="mistral", derived=derived, save_pins=save_pins
    )
    finishing = asyncio.create_task(
        _target_session_store.TargetSessionStore._finish_start(
            cast(Any, store),
            cast(Any, None),
            cast(Any, session),
            cast(Any, None),
            cast(Any, None),
            cast(Any, derived),
        )
    )
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    finishing.cancel()
    tracked = set(store._start_records)
    release.set()

    # Assert
    with pytest.raises(asyncio.CancelledError):
        await finishing
    await asyncio.wait_for(saved.wait(), 5)
    # A delete and the close wait for them meanwhile.
    assert tracked == {"cancelled"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_failed_provider_record_still_saves_the_pins_and_writes_the_pick(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each step after the start runs even when an earlier one fails."""
    # Prepare
    reached, release = threading.Event(), threading.Event()

    def failing(*_: object) -> None:
        reached.set()
        release.wait(10)
        raise OSError("disk full")

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_save_provider", failing
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    first = asyncio.create_task(_run_turn(vibe_client, session_id, "hi"))
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    pick = asyncio.create_task(
        _pick_model(vibe_client, session_id, "alternate", session_only=True)
    )
    await asyncio.sleep(0.2)
    release.set()
    await first
    await pick
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "alternate-model"
    assert (session_folder / "target" / "pins.json").is_file()


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_model_picked_while_the_session_starts_runs_from_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start already read the model: the pick is written once it ends."""
    # Prepare
    reached, release = threading.Event(), threading.Event()
    save_provider = _target_session_store.TargetSessionStore._save_provider

    def held(
        store: _target_session_store.TargetSessionStore, session_id: str, provider: str
    ) -> None:
        reached.set()
        release.wait(10)
        save_provider(store, session_id, provider)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_save_provider", held
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    first = asyncio.create_task(_run_turn(vibe_client, session_id, "hi"))
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    pick = asyncio.create_task(
        _pick_model(vibe_client, session_id, "alternate", session_only=True)
    )
    await asyncio.sleep(0.2)
    release.set()
    await first
    await pick
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model")
async def test_a_model_of_another_provider_picked_while_the_session_starts_is_refused(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start names the provider before it runs, as after it."""
    # Prepare
    reached, release = threading.Event(), threading.Event()
    save_provider = _target_session_store.TargetSessionStore._save_provider

    def held(
        store: _target_session_store.TargetSessionStore, session_id: str, provider: str
    ) -> None:
        reached.set()
        release.wait(10)
        save_provider(store, session_id, provider)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_save_provider", held
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    first = asyncio.create_task(_run_turn(vibe_client, session_id, "hi"))
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    try:
        error = await refused(
            _pick_model(vibe_client, session_id, "other", session_only=True)
        )
    finally:
        release.set()
    await first
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "provider 'mistral'" in error.message
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
@_PICK_SCOPES
async def test_a_model_picked_during_a_turn_waits_for_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    # Prepare
    _, callback_id = waiting_turn

    # Do
    picked = await _pick_model(
        vibe_client, session_id, "alternate", session_only=session_only
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    finished_on = _sent_model(target_model)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.PENDING
    assert finished_on == "mistral-vibe-cli-latest"
    assert _sent_model(target_model) == "alternate-model"


@pytest.fixture
def other_provider_model(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A model with the alias ``other`` on a second, OpenAI-style provider."""
    monkeypatch.setenv("OTHER_API_KEY", "other-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "other",
        "api_base": "https://other.example/v1",
        "api_key_env_var": "OTHER_API_KEY",
        "backend": "generic",
        "api_style": "openai",
    })
    config["models"].append({
        "name": "other-model",
        "provider": "other",
        "alias": "other",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model", "finished_turn")
@_PICK_SCOPES
async def test_a_model_of_another_provider_is_refused_after_the_first_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    error = await refused(
        _pick_model(vibe_client, session_id, "other", session_only=session_only)
    )
    # The refused pick is not kept: a later change applies.
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(
            session_id=session_id, approval_policy="auto-approve"
        ),
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "provider 'mistral'" in error.message
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model")
async def test_a_session_resumed_after_the_default_moved_provider_keeps_its_model(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A change applied later, such as the approval policy, does not fail on it."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = "other"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        switched = RuntimeMutationResponse.model_validate(
            await client.request(
                "session/approvalPolicy/update",
                ApprovalPolicySwitchParams(
                    session_id=session_id, approval_policy="auto-approve"
                ),
            )
        )
        await _run_turn(client, session_id, "again")

    # Assert
    assert switched.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_model_picked_after_the_provider_moved_its_credential_keeps_the_sessions(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Session keeps its provider's endpoint and credential variable, which
    the target runtime refuses to change: only the model changes.
    """
    # Prepare
    await stop_session(vibe_client, session_id)
    monkeypatch.setenv("MOVED_MISTRAL_API_KEY", "moved-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    for provider in config["providers"]:
        if provider["name"] == "mistral":
            provider["api_key_env_var"] = "MOVED_MISTRAL_API_KEY"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        picked = await _pick_model(client, session_id, "alternate", session_only=True)
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_provider_setting_the_target_cannot_run_added_later_fails_no_apply(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The Session keeps its provider's settings: only the model is rewritten."""
    # Prepare
    await stop_session(vibe_client, session_id)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    for provider in config["providers"]:
        if provider["name"] == "mistral":
            provider["extra_headers"] = {"x-added": "later"}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        switched = RuntimeMutationResponse.model_validate(
            await client.request(
                "session/approvalPolicy/update",
                ApprovalPolicySwitchParams(
                    session_id=session_id, approval_policy="auto-approve"
                ),
            )
        )
        picked = await _pick_model(client, session_id, "alternate", session_only=True)
        await _run_turn(client, session_id, "again")

    # Assert
    assert switched.status == RuntimeMutationStatus.APPLIED
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
@_PICK_SCOPES
async def test_a_model_picked_after_a_turn_is_restored_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_only: bool,
) -> None:
    """The Session reopens on the model it ran, as a local one does."""
    # Prepare
    await _pick_model(vibe_client, session_id, "alternate", session_only=session_only)
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model")
async def test_a_session_resumed_after_the_default_moved_provider_accepts_an_unrelated_write(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The resumed Session restores the model it runs, as a local one does, so
    a write that changes no model is not refused for the default's provider.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = "other"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        written = ConfigWriteResponse.model_validate(
            await client.request(
                "config/write",
                ConfigWriteParams(
                    session_id=session_id,
                    ops=[
                        ConfigWriteOpWire(
                            op="set",
                            path="/keep_awake",
                            value=True,
                            target_layer="overrides",
                        )
                    ],
                ),
            )
        )
        await _run_turn(client, session_id, "again")

    # Assert
    assert written.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model", "finished_turn")
async def test_a_session_saved_without_its_provider_keeps_its_model(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """Which models its provider serves is unknown: a pick is refused, and a
    write that changes no model still applies.
    """
    # Prepare
    await stop_session(vibe_client, session_id)
    (session_folder / "target" / "provider").unlink()
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        written = ConfigWriteResponse.model_validate(
            await client.request(
                "config/write",
                ConfigWriteParams(
                    session_id=session_id,
                    ops=[
                        ConfigWriteOpWire(
                            op="set",
                            path="/keep_awake",
                            value=True,
                            target_layer="overrides",
                        )
                    ],
                ),
            )
        )
        error = await refused(
            _pick_model(client, session_id, "other", session_only=True)
        )
        level = ConfigWriteResponse.model_validate(
            await client.request(
                "config/model/write",
                ModelConfigWriteParams(
                    session_id=session_id, reasoning_effort="high", session_only=True
                ),
            )
        )
        await _run_turn(client, session_id, "again")

    # Assert
    assert written.status == RuntimeMutationStatus.APPLIED
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "saved without the provider" in error.message
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"
    # The model it runs still takes a new thinking level.
    assert level.status == RuntimeMutationStatus.APPLIED
    assert _sent_settings(target_model)[2] == "high"


@pytest.fixture
def sampled_models(config_dir: Path) -> None:
    """The default model with its own thinking level and sampling, and the
    alternate model with others; written before the app server starts.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"][0].update({
        "temperature": 0.3,
        "top_p": 0.9,
        "thinking": "high",
        "thinking_levels": ["off", "high"],
    })
    config["models"].append({
        "name": "alternate-model",
        "provider": "mistral",
        "alias": "alternate",
        "temperature": 0.7,
        "thinking": "off",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _sent_settings(target_model: respx.Route) -> tuple[object, object, object]:
    """The temperature, top_p and thinking level of the last model request."""
    sent = json.loads(target_model.calls.last.request.content)
    return sent.get("temperature"), sent.get("top_p"), sent.get("reasoning_effort")


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models")
async def test_the_models_thinking_level_and_sampling_reach_the_target(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As the local runtime sends them, from the first Turn."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    assert _sent_settings(target_model) == (0.3, 0.9, "high")


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models", "finished_turn")
@_PICK_SCOPES
async def test_a_thinking_level_picked_after_a_turn_reaches_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    """It used to answer applied while the target kept the start's level."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    picked = ConfigWriteResponse.model_validate(
        await vibe_client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session_id, reasoning_effort="off", session_only=session_only
            ),
        )
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    # Mistral's name for off.
    assert _sent_settings(target_model) == (0.3, 0.9, "none")


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models", "finished_turn")
async def test_a_model_picked_after_a_turn_brings_its_own_settings(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "alternate-model"
    # It names no thinking levels: off goes out as no field.
    assert _sent_settings(target_model) == (0.7, None, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_session_run_from_an_enqueued_prompt_reopens_on_its_model(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The Rust CLI sends its prompts through the queue, which the target does
    not have: the prompt starts its Turn and pins the model as a start does.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _enqueue(vibe_client, session_id, "hi")
    await until_idle(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = "alternate"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


def _set_default_model(config_dir: Path, alias: str) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = alias
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


async def _write_other_setting(client: AppServerClient, session_id: str) -> None:
    """A write that changes no model, which still sends the model the Session
    derives to the target.
    """
    written = ConfigWriteResponse.model_validate(
        await client.request(
            "config/write",
            ConfigWriteParams(
                session_id=session_id,
                ops=[
                    ConfigWriteOpWire(
                        op="set",
                        path="/keep_awake",
                        value=True,
                        target_layer="overrides",
                    )
                ],
            ),
        )
    )
    assert written.status == RuntimeMutationStatus.APPLIED


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.usefixtures("alternate_model")
async def test_a_session_a_shell_command_started_reopens_on_its_model(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The command starts the Session on the target, which keeps its model
    across a reopen, as after a Turn.
    """
    # Prepare
    await vibe_client.request("session/shellCommand", _shell(session_id, "true"))
    await stop_session(vibe_client, session_id)
    _set_default_model(config_dir, "alternate")
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.usefixtures("alternate_model")
async def test_a_model_picked_for_a_session_no_turn_ran_in_is_restored_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The target runs the pick from the write, before any Turn pins it."""
    # Prepare
    await vibe_client.request("session/shellCommand", _shell(session_id, "true"))
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_session_saved_without_a_model_pin_reopens_on_the_model_it_runs(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A Session saved before it kept pins reopens on the model the target saved."""
    # Prepare
    await stop_session(vibe_client, session_id)
    (session_folder / "target" / "pins.json").unlink()
    _set_default_model(config_dir, "alternate")
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_session_saved_without_its_provider_refuses_settings_of_another_model(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """It runs a model the config no longer names: a thinking level for the
    default is refused, not answered as applied while the target keeps its own.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    (session_folder / "target" / "provider").unlink()
    (session_folder / "target" / "pins.json").unlink()
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"] = [m for m in config["models"] if m["alias"] != "alternate"]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        error = await refused(
            client.request(
                "config/model/write",
                ModelConfigWriteParams(
                    session_id=session_id, reasoning_effort="low", session_only=True
                ),
            )
        )
        await _run_turn(client, session_id, "again")

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "saved without the provider" in error.message
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_session_saved_without_its_provider_refuses_another_compaction_model(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """Which models its provider serves is unknown: it keeps its compaction
    model as it keeps its model.
    """
    # Prepare
    await stop_session(vibe_client, session_id)
    (session_folder / "target" / "provider").unlink()
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        error = await refused(
            client.request(
                "config/write",
                ConfigWriteParams(
                    session_id=session_id,
                    ops=[
                        ConfigWriteOpWire(
                            op="set",
                            path="/compaction_model",
                            value={
                                "name": "summary-model",
                                "provider": "mistral",
                                "alias": "summary",
                            },
                            target_layer="overrides",
                        )
                    ],
                ),
            )
        )

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "saved without the provider" in error.message


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model", "finished_turn")
async def test_a_pick_of_another_provider_the_check_missed_is_refused_at_its_apply(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pick checked before the first command bound the provider is applied
    after: it is refused there, not answered as applied while the Session
    keeps its model.
    """

    # Prepare
    async def checked_before_the_start(
        session: TargetRuntimeSession, config: object
    ) -> None:
        return None

    monkeypatch.setattr(
        TargetRuntimeSession, "check_config_fits", checked_before_the_start
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    error = await refused(
        _pick_model(vibe_client, session_id, "other", session_only=True)
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "cannot switch to a model of provider 'other'" in error.message
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_turn_started_before_the_last_ones_end_settled_runs_the_parked_pick(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target admits a Turn as soon as the last one ends: one started
    before the adapter settles that end still runs the pick parked during it.
    """
    # Prepare
    _, callback_id = waiting_turn
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)

    def not_settled_yet(adapter: object) -> asyncio.Future[None]:
        unsettled = asyncio.get_running_loop().create_future()
        unsettled.set_result(None)
        return unsettled

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter,
        "_settle_configuration_at_turn_end",
        not_settled_yet,
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.PENDING
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models", "finished_turn")
@pytest.mark.parametrize(
    ("pick", "level"),
    [({"model_alias": "alternate"}, None), ({"reasoning_effort": "off"}, "none")],
    ids=["another model", "another level"],
)
async def test_a_pick_reopened_before_any_turn_keeps_its_thinking_level(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    pick: dict[str, str],
    level: str | None,
) -> None:
    """The Turn pinned the default's level, high: a pick the target took sets
    the level the Session reopens on, not that one.
    """
    # Prepare
    picked = ConfigWriteResponse.model_validate(
        await vibe_client.request(
            "config/model/write",
            ModelConfigWriteParams(session_id=session_id, session_only=True, **pick),
        )
    )
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_settings(target_model)[2] == level


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models", "finished_turn")
@pytest.mark.parametrize(
    ("other_model", "level"),
    [(True, None), (False, "none")],
    ids=["another model", "another level"],
)
async def test_a_raw_session_pick_reopened_before_any_turn_keeps_its_thinking_level(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    other_model: bool,
    level: str | None,
) -> None:
    """The Rust CLI's session-only pickers send a raw ``config/write``: the
    level it sets is the one the Session reopens on, not the Turn's ``high``.
    """
    # Prepare
    config = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
    alias = "alternate" if other_model else config["models"][0]["alias"]
    ops = [
        ConfigWriteOpWire(
            op="set",
            path=f"/models/{alias}/thinking",
            value="off",
            target_layer="overrides",
        )
    ]
    if other_model:
        ops.insert(
            0,
            ConfigWriteOpWire(
                op="set", path="/active_model", value=alias, target_layer="overrides"
            ),
        )
    picked = ConfigWriteResponse.model_validate(
        await vibe_client.request(
            "config/write", ConfigWriteParams(session_id=session_id, ops=ops)
        )
    )
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_settings(target_model)[2] == level


_CRAMPED_WINDOW = 32_768
"""A small model's window: its compaction threshold still fits the system
prompt and tool catalog, and not the image message below."""

# A valid 1x1 PNG: the runtime reads the file's dimensions to cost the image.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture
def cramped_model(config_dir: Path) -> Path:
    """A roomy model the Session runs and a cramped one, both reading images;
    written before the app server starts.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"] = [
        {
            "name": "roomy-model",
            "provider": "mistral",
            "alias": "roomy",
            "supports_images": True,
        },
        {
            "name": "cramped-model",
            "provider": "mistral",
            "alias": "cramped",
            "supports_images": True,
            "max_context_length": _CRAMPED_WINDOW,
        },
    ]
    config["active_model"] = "roomy"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return config_file


@pytest.mark.asyncio
@_PICK_SCOPES
async def test_a_model_the_conversation_does_not_fit_is_refused_before_it_is_saved(
    cramped_model: Path,
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    """*Prepare*: A target Session whose newest message holds an image and more
    text than a cramped model's compaction threshold. A message with an image
    cannot be truncated, so the context cannot move to that model.
    *Do*: Pick the cramped model, the way `/model` does, then run a Turn.
    *Assert*: The pick is refused as invalid params before it is saved, as on a
    local Session: config.toml still names the roomy model, and the Turn runs
    on it.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("noted"))
    await vibe_client.request(
        "turn/start",
        TurnStartParams(
            session_id=session_id,
            message=[
                TextContentBlock(text="look " * 30_000),
                ImageContentBlock(
                    attachment=ImageAttachment(
                        source=InlineImageSource(
                            data=base64.b64encode(_PNG).decode("ascii")
                        ),
                        alias="shot.png",
                        mime_type="image/png",
                    )
                ),
            ],
        ),
    )
    await until_idle(vibe_client, session_id)

    # Do
    error = await refused(
        _pick_model(vibe_client, session_id, "cramped", session_only=session_only)
    )
    shown = ConfigReadResponse.model_validate(
        await vibe_client.request(
            "config/read", ConfigReadParams(session_id=session_id)
        )
    )
    await _run_turn(vibe_client, session_id, "still here?")

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert shown.config.active_model.alias == "roomy"
    assert _sent_model(target_model) == "roomy-model"
    persisted = tomllib.loads(cramped_model.read_text(encoding="utf-8"))
    assert persisted["active_model"] == "roomy"


_MAX_OUTPUT = 4_096
"""The max output of the models ``output_caps`` sets up."""


@pytest.fixture
def output_caps(config_dir: Path, request: pytest.FixtureRequest) -> tuple[int, int]:
    """Vibe's agent and compaction output caps set to the test's values, on
    models whose max output is ``_MAX_OUTPUT`` and whose window leaves more
    room than that.

    Also adds ``smaller``, a model whose max output is half as large.
    """
    agent_cap, compaction_cap = request.param
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["agent_max_output_tokens"] = agent_cap
    config["compaction_max_output_tokens"] = compaction_cap
    config["models"].append({
        "name": "smaller-model",
        "provider": "mistral",
        "alias": "smaller",
    })
    for model in config["models"]:
        model["max_output_tokens"] = _MAX_OUTPUT
        model["max_context_length"] = 262_144
        model["auto_compact_threshold"] = 200_000
    config["models"][-1]["max_output_tokens"] = _MAX_OUTPUT // 2
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return agent_cap, compaction_cap


async def _sent_requests(
    client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    answer: Callable[..., httpx.Response],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A Turn's request and a compaction's."""
    target_model.mock(return_value=answer("Done"))
    await _run_turn(client, session_id, "hi")
    await client.request("session/compact", SessionCompactParams(session_id=session_id))
    agent, *_, compaction = (
        json.loads(call.request.content) for call in target_model.calls
    )
    return agent, compaction


async def _sent_caps(
    client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    answer: Callable[..., httpx.Response],
) -> tuple[int | None, int | None]:
    """The ``max_tokens`` of a Turn's request and of a compaction's."""
    agent, compaction = await _sent_requests(client, session_id, target_model, answer)
    return agent.get("max_tokens"), compaction.get("max_tokens")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_caps", "sent"),
    [
        ((100_000, 100_000), (_MAX_OUTPUT, _MAX_OUTPUT)),
        ((1_000, 2_000), (1_000, 2_000)),
        ((1_000, 0), (1_000, None)),
        ((0, 0), (None, None)),
    ],
    ids=["above-max-output", "within-bounds", "agent-only", "none"],
    indirect=["output_caps"],
)
async def test_output_caps_reach_the_target_held_to_the_models_max_output(
    output_caps: tuple[int, int],
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    sent: tuple[int | None, int | None],
) -> None:
    # Do
    caps = await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert caps == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("output_caps", [(100_000, 100_000)], indirect=True)
async def test_output_caps_follow_a_model_picked_before_the_first_prompt(
    output_caps: tuple[int, int],
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    await vibe_client.request(
        "config/model/write",
        ModelConfigWriteParams(
            session_id=session_id, model_alias="smaller", session_only=True
        ),
    )

    # Do
    caps = await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert caps == (_MAX_OUTPUT // 2, _MAX_OUTPUT // 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("output_caps", [(100_000, 100_000)], indirect=True)
async def test_compaction_follows_a_model_picked_after_a_turn(
    output_caps: tuple[int, int],
    finished_turn: str,
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Compaction runs on the picked model, with its bound, as on the local runtime."""
    # Prepare
    await _pick_model(vibe_client, session_id, "smaller", session_only=True)
    target_model.calls.clear()

    # Do
    caps = await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert caps == (_MAX_OUTPUT // 2, _MAX_OUTPUT // 2)
    assert _sent_model(target_model) == "smaller-model"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_caps", "sent"),
    [((0, 0), (500, 500)), ((1_000, 300), (500, 300))],
    ids=["no-cap", "capped"],
    indirect=["output_caps"],
)
async def test_the_sessions_own_limit_reaches_the_target(
    output_caps: tuple[int, int],
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    sent: tuple[int, int],
) -> None:
    """Sent on every request as the local runtime sends it, with or without caps."""
    # Prepare
    await vibe_client.request(
        "session/settings/update",
        SessionSettingsUpdateParams(session_id=session_id, max_tokens=500),
    )

    # Do
    caps = await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert caps == sent


@pytest.fixture
def summary_model(config_dir: Path, output_caps: tuple[int, int]) -> str:
    """A compaction model named in the config, after ``output_caps`` wrote it."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["compaction_model"] = {
        "name": "summary-model",
        "provider": "mistral",
        "alias": "summary",
        "max_output_tokens": _MAX_OUTPUT // 4,
    }
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return "summary-model"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_caps", "sent"),
    [((0, 0), None), ((100_000, 100_000), _MAX_OUTPUT // 4)],
    ids=["no-cap", "capped"],
    indirect=["output_caps"],
)
async def test_a_configured_compaction_model_compacts_with_its_own_bound(
    summary_model: str,
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    sent: int | None,
) -> None:
    # Do
    await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    compaction = json.loads(target_model.calls.last.request.content)
    assert (compaction["model"], compaction.get("max_tokens")) == (summary_model, sent)


def _configure(
    config_dir: Path, every_model: dict[str, Any] | None = None, **settings: Any
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    for model in config["models"]:
        model.update(every_model or {})
    config.update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def sampling(config_dir: Path) -> None:
    """Sampling settings on the agent's models and on a compaction model."""
    _configure(
        config_dir,
        {"temperature": 0.3, "top_p": 0.9, "thinking": "high"},
        compaction_model={
            "name": "summary-model",
            "provider": "mistral",
            "alias": "summary",
            "temperature": 0.5,
            "top_p": 0.6,
        },
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampling")
async def test_the_models_sampling_settings_reach_the_target(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Do
    agent, compaction = await _sent_requests(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert (agent["temperature"], agent["top_p"], agent["reasoning_effort"]) == (
        0.3,
        0.9,
        "high",
    )
    assert (compaction["temperature"], compaction["top_p"]) == (0.5, 0.6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_settings", "context"),
    [
        ({"max_context_length": 40_000}, 22_000),
        ({"auto_compact_threshold": 60_000}, 65_000),
    ],
    ids=["window", "threshold"],
)
async def test_a_target_session_compacts_where_the_model_config_says(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    model_settings: dict[str, int],
    context: int,
) -> None:
    """The first answer brings the context to ``context`` tokens, below the
    runtime's own default threshold for the model.
    """
    # Prepare
    _configure(config_dir, model_settings)
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first", completion_tokens=context),
            backend_contract_mistral_response("<summary>first</summary>"),
            backend_contract_mistral_response("second"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        session_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, session_id, "one")
        await _run_turn(client, session_id, "two")

    # Assert: the second Turn compacted before its model call.
    assert target_model.call_count == 3


@pytest.mark.asyncio
async def test_a_configured_compaction_model_brings_its_own_window(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    _configure(
        config_dir,
        compaction_model={
            "name": "summary-model",
            "provider": "mistral",
            "alias": "summary",
            "max_context_length": 32_000,
        },
    )
    compactions: list[Any] = []
    current = _target_session_store._agent_config

    def recorded(*args: Any, **kwargs: Any) -> Any:
        agent, provider = current(*args, **kwargs)
        compactions.append(agent.compaction_completion)
        return agent, provider

    monkeypatch.setattr(_target_session_store, "_agent_config", recorded)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    async with _another_client(process_services) as client:
        session_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, session_id, "hi")

    # Assert
    [compaction] = compactions
    assert compaction["context_window"] == 32_000


@pytest.mark.asyncio
async def test_a_resumed_target_session_keeps_its_history(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resumed in another app server, with the opt-in off: the saved runtime wins."""
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first"),
            backend_contract_mistral_response("second"),
        ]
    )
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")
        read = await read_session(client, session_id)

    # Assert
    assert _texts(read) == ["hi", "first", "again", "second"]
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    assert [message["content"] for message in sent[1:]] == ["hi", "first", "again"]


def _sent_metadata(model: respx.Route) -> list[dict[str, str]]:
    """The metadata of each model call ``model`` answered, in order."""
    return [
        json.loads(call.request.content)["metadata"]
        for call in model.calls
        if call.request.url.path.endswith("/chat/completions")
    ]


def _sent_message_ids(model: respx.Route) -> list[str | None]:
    return [metadata.get("message_id") for metadata in _sent_metadata(model)]


@pytest.mark.asyncio
async def test_each_model_call_carries_vibes_attribution_across_turns_and_resume(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target-runtime Session whose first Turn runs a tool.
    *Do*: Queue a prompt as the CLI does, start a Turn with a client message
        ID, then resume the Session in another app server and start a third.
    *Assert*: Every model call carries the Session, the message it answers,
        its call type and Vibe's launch context, as local Sessions send them.
    """
    # Prepare
    (workspace / "note.txt").write_text("hello", encoding="utf-8")
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "read_file", {"path": "note.txt"}
            ),
            backend_contract_mistral_response("read"),
            backend_contract_mistral_response("second"),
            backend_contract_mistral_response("third"),
        ]
    )

    async def run(client: AppServerClient, text: str, message_id: str) -> None:
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text=text)],
                client_user_message_id=message_id,
            ),
        )
        await until_idle(client, session_id)

    # Do
    await _enqueue(vibe_client, session_id, "read it", entry_id="user-1")
    await until_idle(vibe_client, session_id)
    await run(vibe_client, "again", "user-2")
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await run(client, "once more", "user-3")

    # Assert
    sent = _sent_metadata(target_model)
    assert [
        (metadata["session_id"], metadata["message_id"], metadata["call_type"])
        for metadata in sent
    ] == [
        (session_id, "user-1", "main_call"),
        (session_id, "user-1", "secondary_call"),
        (session_id, "user-2", "main_call"),
        (session_id, "user-3", "main_call"),
    ]
    for metadata in sent:
        assert {
            key: metadata.get(key)
            for key in ("call_source", "host_kind", "parent_session_id")
        } == {
            "call_source": "vibe_code",
            "host_kind": "local",
            "parent_session_id": None,
        }
        assert metadata["version"]
        assert metadata["agent_entrypoint"]


@pytest.mark.asyncio
async def test_a_resumed_left_turn_attributes_the_model_call_it_resends(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target-runtime Turn whose model call has started.
    *Do*: Stop the app server while that call is open, then resume the Session.
    *Assert*: The call the runtime resends carries the Session and the message,
        as a call started after resume does.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            ),
            backend_contract_mistral_response("continued"),
        ]
    )
    try:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="hi")],
                client_user_message_id="user-left",
            ),
        )
        await asyncio.wait_for(started.wait(), timeout=10)
        await stop_session(vibe_client, session_id)
    finally:
        release.set()

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await until_idle(client, session_id)

    # Assert
    sent = _sent_metadata(target_model)
    assert len(sent) >= 2
    resent = sent[-1]
    assert (resent["session_id"], resent["message_id"]) == (session_id, "user-left")
    assert {
        key: resent.get(key)
        for key in ("call_source", "host_kind", "parent_session_id")
    } == {"call_source": "vibe_code", "host_kind": "local", "parent_session_id": None}
    assert resent["version"]
    assert resent["agent_entrypoint"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_model_picked_during_a_resumed_left_turn_waits_for_its_end(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The Turn the stopped process left runs on after the resume: a pick made
    meanwhile applies from the next Turn, not to that one's later calls.
    """
    # Prepare
    left, release_left = asyncio.Event(), asyncio.Event()
    resent, release_resent = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=left, release=release_left
            ),
            backend_contract_gated_mistral_response(
                "continued", started=resent, release=release_resent
            ),
            backend_contract_mistral_response("next"),
        ]
    )
    try:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="hi")]
            ),
        )
        await asyncio.wait_for(left.wait(), timeout=10)
        await stop_session(vibe_client, session_id)
    finally:
        release_left.set()

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        try:
            await asyncio.wait_for(resent.wait(), timeout=10)
            picked = await _pick_model(
                client, session_id, "alternate", session_only=True
            )
        finally:
            release_resent.set()
        await until_idle(client, session_id)
        resumed_turn_model = json.loads(target_model.calls[1].request.content)["model"]
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.PENDING
    assert resumed_turn_model == "mistral-vibe-cli-latest"
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
async def test_a_session_resumed_on_its_own_connection_keeps_its_attribution(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target-runtime Session that ran a Turn.
    *Do*: Resume it on the connection that has it open, which closes the
        view it replaces, then start a Turn.
    *Assert*: The new Turn's model call still carries the Session and its message.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first"),
            backend_contract_mistral_response("second"),
        ]
    )

    async def run(text: str, message_id: str) -> None:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text=text)],
                client_user_message_id=message_id,
            ),
        )
        await until_idle(vibe_client, session_id)

    await run("hi", "user-1")

    # Do
    await _resume(vibe_client, session_id)
    await run("again", "user-2")

    # Assert
    assert [
        (metadata["session_id"], metadata["message_id"])
        for metadata in _sent_metadata(target_model)
    ] == [(session_id, "user-1"), (session_id, "user-2")]


@pytest.mark.asyncio
async def test_a_prompt_refused_during_a_turn_leaves_the_turns_message_on_its_calls(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target-runtime Session whose Turn, started with a client
        message ID, waits for an approval.
    *Do*: Start another prompt, which is refused while the Turn runs, then
        approve.
    *Assert*: The Turn's later model call still names the message it answers.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    incoming = vibe_client.incoming()
    try:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="write it")],
                client_user_message_id="user-1",
            ),
        )
        request = await _next_message(incoming, ServerRequest, "callback/call")
    finally:
        await incoming.aclose()
    callback_id = CallbackCallParams.model_validate(request.params).callback.callback_id
    await vibe_client.respond(request.id, CallbackCallResponse(callback_id=callback_id))

    # Do
    await refused(
        vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="while busy")],
                client_user_message_id="user-refused",
            ),
        )
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert _sent_message_ids(target_model) == ["user-1", "user-1"]


@pytest.mark.asyncio
async def test_a_turn_started_without_a_message_id_names_its_message_on_every_call(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target-runtime Session whose Turn runs a tool.
    *Do*: Start the Turn without a client message ID, as ``vibe -p`` does.
    *Assert*: Both model calls name the Turn's user message by its history ID.
    """
    # Prepare
    (workspace / "note.txt").write_text("hello", encoding="utf-8")
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "read_file", {"path": "note.txt"}
            ),
            backend_contract_mistral_response("read"),
        ]
    )

    # Do
    await _run_turn(vibe_client, session_id, "read it")

    # Assert
    read = await read_session(vibe_client, session_id)
    [user] = [
        entry.id
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert _sent_message_ids(target_model) == [user, user]


@pytest.mark.asyncio
async def test_a_resume_that_interrupts_the_left_turn_ends_it(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Turn a stopped process left waiting on an approval ends as interrupted,
    and only the resume that ended one says so.
    """
    # Prepare
    turn_id, _ = waiting_turn
    opened = _record_opened_sessions(monkeypatch)
    await stop_session(vibe_client, session_id)
    resume = SessionResumeParams(session_id=session_id, interrupt_left_turn=True)

    # Do
    async with _another_client(process_services) as client:
        await client.request("session/resume", resume)
        await until_idle(client, session_id)
        after_resume = (await read_session(client, session_id)).state.turns or []
        target_model.mock(return_value=backend_contract_mistral_response("Done"))
        await _run_turn(client, session_id, "again")
        after_prompt = (await read_session(client, session_id)).state.turns or []
        await stop_session(client, session_id)
    async with _another_client(process_services) as client:
        await client.request("session/resume", resume)

    # Assert
    assert (after_resume[-1].id, after_resume[-1].status.value) == (
        turn_id,
        "interrupted",
    )
    assert after_prompt[-1].status.value == "completed"
    assert not (workspace / "note.txt").exists()
    assert [session.ended_left_turn for session in opened] == [True, False]


def _record_opened_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> list[TargetRuntimeSession]:
    """The target Sessions opened from now on, in order."""
    opened: list[TargetRuntimeSession] = []

    class _Recorded(TargetRuntimeSession):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            opened.append(self)

    monkeypatch.setattr(_target_session_store, "TargetRuntimeSession", _Recorded)
    return opened


@pytest.mark.asyncio
async def test_a_resumed_target_session_keeps_the_credential_of_its_provider(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The active model moved to another provider meanwhile: its key must not
    reach the endpoint the Session was saved with.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    monkeypatch.setenv("OTHER_API_KEY", "other-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "other",
        "api_base": "https://api.mistral.ai/v1",
        "api_key_env_var": "OTHER_API_KEY",
        "backend": "mistral",
    })
    config["models"].append({
        "name": "other-model",
        "provider": "other",
        "alias": "other",
    })
    config["active_model"] = "other"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    headers = target_model.calls.last.request.headers
    assert headers["authorization"] == "Bearer mock"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_target_session_another_app_server_holds_is_refused_on_resume(
    session_id: str, process_services: ProcessServices
) -> None:
    # Do
    async with _another_client(process_services) as client:
        error = await refused(_resume(client, session_id))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"harnessCode": "session_busy"}
    assert error.message == f"Session is already open: {session_id}"


@pytest.mark.asyncio
async def test_a_prompt_on_a_session_another_app_server_took_is_refused_as_busy(
    vibe_client: AppServerClient, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The target reopens a Session that left its memory, and refuses it when
    another process took its lock meanwhile.
    """
    # Prepare
    send = TargetSessionApiTransport._send

    async def refusing(
        self: TargetSessionApiTransport, method: str, *args: Any
    ) -> dict[str, Any]:
        if method == "app_server/session/turn/start":
            raise SessionControlPlaneError(SESSION_IN_USE, "held elsewhere")
        return await send(self, method, *args)

    monkeypatch.setattr(TargetSessionApiTransport, "_send", refusing)

    # Do
    error = await refused(_start_turn(vibe_client, session_id, "hi"))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"harnessCode": "session_busy"}
    assert error.message == f"Session is already open: {session_id}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_compaction_the_provider_refuses_is_a_compaction_failure(
    vibe_client: AppServerClient, session_id: str, target_model: respx.Route
) -> None:
    # Prepare
    target_model.mock(
        return_value=httpx.Response(400, json={"message": "provider rejected it"})
    )

    # Do
    error = await refused(
        vibe_client.request(
            "session/compact", SessionCompactParams(session_id=session_id)
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.COMPACTION_FAILED
    assert error.data == {
        "reason": "completion_rejected",
        "details": {"status_code": 400},
    }


@pytest.fixture
def priced_model(config_dir: Path) -> None:
    """The model priced so one reply of the suite (100 input and 50 output
    tokens) costs $0.0002. Set before the app server starts, which reads it then.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"][0] |= {"input_price": 1.0, "output_price": 2.0}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


_RUN_LIMITS = [
    # One reply spends 150 tokens and $0.0002.
    pytest.param({"max_session_tokens": 150}, "token_limit", id="tokens"),
    pytest.param({"max_price": 0.0002}, "price_limit", id="price"),
]


async def _start_with_limits(
    client: AppServerClient, workspace: Path, limits: dict[str, Any]
) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace), **limits)),
        )
    )
    return started.state.session.id


async def _turn_ending(
    client: AppServerClient, session_id: str, text: str
) -> tuple[str, str | None]:
    """How the Turn that ``text`` starts ends, and its budget stop reason."""
    await _run_turn(client, session_id, text)
    turn = ((await read_session(client, session_id)).state.turns or [])[-1]
    return turn.status.value, turn.budget_stop_reason


def _prompts_sent(model: respx.Route) -> list[str]:
    """The last user message of each model call."""
    return [
        json.loads(call.request.content)["messages"][-1]["content"]
        for call in model.calls
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("priced_model")
@pytest.mark.parametrize(("limits", "reason"), _RUN_LIMITS)
async def test_a_spent_run_limit_interrupts_the_next_turn_before_its_model_call(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    limits: dict[str, Any],
    reason: str,
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    session_id = await _start_with_limits(vibe_client, workspace, limits)

    # Do
    endings = [
        await _turn_ending(vibe_client, session_id, "first"),
        await _turn_ending(vibe_client, session_id, "second"),
    ]

    # Assert
    assert endings == [("completed", None), ("interrupted", reason)]
    assert "second" not in _prompts_sent(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("priced_model", "finished_turn")
@pytest.mark.parametrize(("limits", "reason"), _RUN_LIMITS)
async def test_a_resumed_target_session_spends_the_new_runs_limit(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    limits: dict[str, Any],
    reason: str,
) -> None:
    """A resumed Session is held to the limits its resume sets."""
    # Prepare
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await client.request(
            "session/resume",
            SessionResumeParams(
                session_id=session_id,
                agent_config=AgentConfig(cwd=str(workspace), **limits),
            ),
        )
        endings = [
            await _turn_ending(client, session_id, "first"),
            await _turn_ending(client, session_id, "second"),
        ]

    # Assert
    assert endings == [("completed", None), ("interrupted", reason)]
    assert "second" not in _prompts_sent(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_refused_resume_leaves_no_limit_to_the_next_resume(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A resume refused while another app server holds the Session sets no
    limit on a later resume without one.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await refused(
            client.request(
                "session/resume",
                SessionResumeParams(
                    session_id=session_id,
                    agent_config=AgentConfig(
                        cwd=str(workspace), max_session_tokens=150
                    ),
                ),
            )
        )
        await stop_session(vibe_client, session_id)
        await _resume(client, session_id)
        endings = [
            await _turn_ending(client, session_id, "first"),
            await _turn_ending(client, session_id, "second"),
        ]

    # Assert
    assert endings == [("completed", None), ("completed", None)]


@pytest.mark.asyncio
@pytest.mark.usefixtures("priced_model")
async def test_a_run_without_limits_is_not_stopped(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    endings = [
        await _turn_ending(vibe_client, session_id, "first"),
        await _turn_ending(vibe_client, session_id, "second"),
    ]

    # Assert
    assert endings == [("completed", None), ("completed", None)]


@pytest.fixture
def other_folder(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """A trusted folder with its own instructions and a file only it has.

    Trusted as a client's trust prompt does before a move: its AGENTS.md
    applies only then.
    """
    # Apart from the Session's folder and the tests' own folders.
    folder = tmp_path_factory.mktemp("other")
    (folder / "AGENTS.md").write_text("Answer like a pirate.")
    (folder / "only-here.txt").write_text("found it")
    trusted_folders_manager.trust_for_session(folder)
    yield folder
    trusted_folders_manager.revoke_session_trust(folder)


async def _runtime(client: AppServerClient, session_id: str) -> RuntimeSnapshot:
    return RuntimeReadResponse.model_validate(
        await client.request("runtime/read", RuntimeReadParams(session_id=session_id))
    ).runtime


async def _relocate(
    client: AppServerClient, session_id: str, cwd: Path
) -> SessionRelocateResponse:
    return SessionRelocateResponse.model_validate(
        await client.request(
            "session/relocate",
            SessionRelocateParams(session_id=session_id, cwd=str(cwd)),
        )
    )


def _system_prompt(target_model: respx.Route) -> str:
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    return "\n".join(m["content"] for m in sent if m["role"] == "system")


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_session_moves_and_its_next_turn_runs_in_the_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The tools run there, the model reads its instructions and is told of the
    move, and clients see the move as on a local Session.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                # As the runtime asks about it: a relative path would be
                # judged inside the previous folder too.
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    moved = await _relocate(vibe_client, session_id, other_folder)
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")

    # Assert
    assert prompts == []
    assert moved.state.session.cwd == str(other_folder)
    [checkpoint] = [
        entry
        for entry in moved.state.history or []
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "relocation"
    ]
    assert checkpoint.details == {
        "cwd": str(other_folder),
        "previousCwd": str(workspace),
    }
    assert "Answer like a pirate." in _system_prompt(target_model)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert f"The working directory changed from {workspace} to {other_folder}" in sent
    assert "found it" in sent
    assert _meta(session_folder)["environment"]["working_directory"] == str(
        other_folder
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_move_whose_read_fails_still_runs_in_the_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runtime moved the Session with its config/write: a failed read after
    it must not leave Vibe judging its calls in the previous folder.
    """
    # Prepare
    read = SessionApiPath.read
    moving = True

    async def failing_while_moving(self: SessionApiPath, params: Any) -> Any:
        # Only the read after the runtime moved it, not those that prepare it.
        if moving and self._adapter.cwd == str(other_folder):
            raise RuntimeError("read failed")
        return await read(self, params)

    monkeypatch.setattr(SessionApiPath, "read", failing_while_moving)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    error = await refused(_relocate(vibe_client, session_id, other_folder))
    moving = False
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")
    moved = await read_session(vibe_client, session_id)

    # Assert
    assert error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert prompts == []
    assert moved.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_moved_session_streams_paths_from_its_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The events a client follows show paths as a read of the moved Session does."""
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    await _relocate(vibe_client, session_id, other_folder)
    incoming = vibe_client.incoming()
    streamed: list[str] = []

    async def follow() -> None:
        async for message in incoming:
            if isinstance(message, Notification):
                streamed.append(message.model_dump_json())

    following = asyncio.create_task(follow())

    # Do
    try:
        await _run_turn(vibe_client, session_id, "read it")
    finally:
        following.cancel()
        with suppress(asyncio.CancelledError):
            await following
        await incoming.aclose()

    # Assert
    sent = "\n".join(streamed)
    assert '"summary":"Reading only-here.txt"' in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_model_picked_for_the_session_survives_a_move(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The move keeps the Session's own model, as a local move keeps its pin."""
    # Prepare
    await vibe_client.request(
        "config/model/write",
        ModelConfigWriteParams(
            session_id=session_id, model_alias="alternate", session_only=True
        ),
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    sent = json.loads(target_model.calls.last.request.content)
    assert sent["model"] == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_an_approval_policy_picked_for_the_session_survives_a_move(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The move keeps the Session's policy, and the gate answers by it."""
    # Prepare
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(
            session_id=session_id, approval_policy="auto-approve"
        ),
    )
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    prompts = await _run_answering(vibe_client, session_id, "write it", "deny")
    runtime = await _runtime(vibe_client, session_id)

    # Assert
    assert prompts == []
    assert (other_folder / "note.txt").exists()
    assert runtime.active_approval_policy.name == "auto-approve"


@pytest.fixture
def reviewer_agent_active(config_dir: Path) -> None:
    """``reviewer`` the default agent, before the app server starts."""
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "reviewer.toml").write_text(
        'display_name = "Reviewer"\ninstructions = "Review the code."\n',
        encoding="utf-8",
    )
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["default_agent"] = "reviewer"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent_active", "finished_turn")
async def test_the_agent_a_session_runs_survives_a_move(
    vibe_client: AppServerClient, session_id: str, other_folder: Path
) -> None:
    """The new folder's own default agent does not replace it: a target
    Session keeps the instructions and tools it started with.
    """
    # Prepare
    (other_folder / ".vibe").mkdir(exist_ok=True)
    (other_folder / ".vibe" / "config.toml").write_text(
        'default_agent = "default"\n', encoding="utf-8"
    )

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    runtime = await _runtime(vibe_client, session_id)

    # Assert
    assert runtime.active_agent.name == "reviewer"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_move_reply_covers_the_events_of_the_move(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that applies the reply is not sent the move's checkpoint again,
    even when the stream publishes the move's events after the reply's read.
    """
    # Prepare
    publish = SessionApiPath._batch_events

    async def publish_late(
        self: SessionApiPath, *args: Any, **kwargs: Any
    ) -> AsyncIterator[Any]:
        await asyncio.sleep(0.3)
        async for event in publish(self, *args, **kwargs):
            yield event

    monkeypatch.setattr(SessionApiPath, "_batch_events", publish_late)
    incoming = vibe_client.incoming()
    added: list[tuple[int, str]] = []

    async def follow() -> None:
        async for message in incoming:
            if isinstance(message, Notification) and message.method == (
                "history/entryAdded"
            ):
                params = cast(dict[str, Any], message.params)
                added.append((params["eventId"], params["entry"]["type"]))

    following = asyncio.create_task(follow())

    # Do
    try:
        moved = await _relocate(vibe_client, session_id, other_folder)
        await until_idle(vibe_client, session_id)
        await asyncio.sleep(0.2)
    finally:
        following.cancel()
        with suppress(asyncio.CancelledError):
            await following
        await incoming.aclose()

    # Assert
    checkpoints = [event for event, kind in added if kind == "checkpoint"]
    assert checkpoints
    assert all(event <= moved.state.event_id for event in checkpoints)


@pytest.mark.asyncio
async def test_a_session_moved_before_its_first_turn_starts_in_the_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The runtime has no Session to move yet: it starts in the new folder."""
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-here.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    moved = await _relocate(vibe_client, session_id, other_folder)
    await _run_turn(vibe_client, session_id, "read it")

    # Assert
    assert moved.state.session.cwd == str(other_folder)
    assert "Answer like a pirate." in _system_prompt(target_model)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_model_picked_after_a_move_before_the_first_prompt_runs_it(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The Session starts from the configuration of the folder it moved to."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _relocate(vibe_client, session_id, other_folder)

    # Do
    await vibe_client.request(
        "config/model/write",
        ModelConfigWriteParams(
            session_id=session_id, model_alias="alternate", session_only=True
        ),
    )
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    sent = json.loads(target_model.calls.last.request.content)
    assert sent["model"] == "alternate-model"


@pytest.mark.asyncio
async def test_a_session_saved_without_its_folder_is_not_moved(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As every target Session saved before moves were supported."""
    # Prepare
    started_with = _target_session_store._agent_config

    def without_folder(*args: Any, **kwargs: Any) -> Any:
        agent_config, provider = started_with(*args, **kwargs)
        return agent_config.model_copy(update={"workdir": None}), provider

    monkeypatch.setattr(_target_session_store, "_agent_config", without_folder)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")

    # Do
    error = await refused(
        vibe_client.request(
            "session/relocate",
            SessionRelocateParams(session_id=session_id, cwd=str(other_folder)),
        )
    )

    # Assert
    read = await read_session(vibe_client, session_id)
    assert error.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}
    assert read.state.session.cwd == str(workspace)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_moved_session_reopens_in_its_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    await _relocate(vibe_client, session_id, other_folder)
    await stop_session(vibe_client, session_id)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-here.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "read it")
        read = await read_session(client, session_id)

    # Assert
    assert read.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
@pytest.mark.parametrize("read_model_saved", [True, False], ids=["saved", "lost"])
async def test_a_moved_session_reopens_in_its_new_folder_without_its_metadata(
    read_model_saved: bool,
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The runtime's journal committed the move, but ``meta.json`` still names
    the old folder, as when the process stops before writing it; so may the
    runtime's read model, saved after the journal. The reopen follows the journal.
    """
    # Prepare
    await _relocate(vibe_client, session_id, other_folder)
    await stop_session(vibe_client, session_id)
    meta = _meta(session_folder)
    meta["environment"]["working_directory"] = str(workspace)
    (session_folder / "meta.json").write_text(json.dumps(meta))
    if not read_model_saved:
        record = session_folder / "target" / "session.record.json"
        saved = json.loads(record.read_text())
        saved["agentConfig"]["workdir"] = str(workspace)
        record.write_text(json.dumps(saved))
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        prompts = await _run_answering(client, session_id, "read it", "deny")
        read = await read_session(client, session_id)

    # Assert
    assert prompts == []
    assert read.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_move_the_runtime_refuses_is_a_configuration_refusal(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    other_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a refused model write is: the Session stays where it was."""

    # Prepare
    async def refuse(self: SessionConfigWriter, change: Any, **kwargs: Any) -> Any:
        raise SessionConfigRejectedError(
            "The folder is not allowed", code="invalid_workdir"
        )

    monkeypatch.setattr(SessionConfigWriter, "update", refuse)

    # Do
    error = await refused(_relocate(vibe_client, session_id, other_folder))
    monkeypatch.undo()
    read = await read_session(vibe_client, session_id)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert "The folder is not allowed" in error.message
    assert read.state.session.cwd == str(workspace)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_session_moved_into_a_managed_worktree_reopens_there(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As Desktop moves a Session into a worktree: Vibe holds the worktree for
    the Session, and a reopen in another process opens the Session there.
    """
    # Prepare
    from git import Repo

    from vibe.core.git.worktree import WorktreeRepository
    from vibe.core.git.worktree.record import WorktreeClaim

    repository = Repo.init(workspace, initial_branch="main")
    repository.config_writer().set_value("user", "name", "Tester").release()
    repository.config_writer().set_value("user", "email", "t@example.com").release()
    (workspace / "only-in-git.txt").write_text("tracked\n", encoding="utf-8")
    repository.index.add(["only-in-git.txt"])
    repository.index.commit("initial")
    with WorktreeRepository.open(workspace) as worktrees:
        worktree = worktrees.prepare("moved-here").path.resolve()

    # Do
    moved = await _relocate(vibe_client, session_id, worktree)
    claim = WorktreeClaim.locate(worktree)
    record = None if claim is None else claim.read()
    await stop_session(vibe_client, session_id)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-in-git.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "read it")
        read = await read_session(client, session_id)

    # Assert
    assert moved.state.session.cwd == str(worktree)
    assert record is not None
    assert record.ever_held
    assert read.state.session.cwd == str(worktree)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "tracked" in sent


@pytest.fixture
def separate_compaction_model(config_dir: Path) -> None:
    """A compaction model apart from the agent's, before the app server starts."""
    _configure(
        config_dir,
        compaction_model={
            "name": "summary-model",
            "provider": "mistral",
            "alias": "summary",
            "max_context_length": 32_000,
        },
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("separate_compaction_model", "finished_turn")
async def test_a_move_writes_the_new_folders_compaction_window(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new folder's config gives the compaction model another window."""
    # Prepare
    (other_folder / ".vibe").mkdir(exist_ok=True)
    (other_folder / ".vibe" / "config.toml").write_text(
        tomli_w.dumps({
            "compaction_model": {
                "name": "summary-model",
                "provider": "mistral",
                "alias": "summary",
                "max_context_length": 16_000,
            }
        }),
        encoding="utf-8",
    )
    written: list[Any] = []
    write = _session_api_commands._with_target_model

    def recorded(current: Any, **kwargs: Any) -> Any:
        agent = write(current, **kwargs)
        written.append(agent)
        return agent

    monkeypatch.setattr(_session_api_commands, "_with_target_model", recorded)

    # Do
    await _relocate(vibe_client, session_id, other_folder)

    # Assert
    [moved] = written
    assert moved.compaction_completion is not None
    assert moved.compaction_completion["context_window"] == 16_000


@pytest.mark.asyncio
async def test_a_move_before_the_first_message_shows_from_that_message(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Nothing is saved at the move, as on the local runtime; the first message
    starts the Session where it opened and moves it, so its history shows it.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    saved_at_the_move = (session_folder / "target").exists()
    await _run_turn(vibe_client, session_id, "hi")
    read = await read_session(vibe_client, session_id)

    # Assert
    assert not saved_at_the_move
    history = read.state.history or []
    [checkpoint] = [
        entry
        for entry in history
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "relocation"
    ]
    assert checkpoint.details == {
        "cwd": str(other_folder),
        "previousCwd": str(workspace),
    }
    first_message = next(
        entry for entry in history if isinstance(entry, PublicMessageEntry)
    )
    assert history.index(checkpoint) < history.index(first_message)
    assert read.state.session.cwd == str(other_folder)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_session_moves_and_reopens_in_another_app_server(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As Desktop moves a Session it shows but has not open, then opens it: the
    move is saved, and the open binds the Session in its new folder with its
    credential, as an open that followed no move does.
    """
    # Prepare
    await stop_session(vibe_client, session_id)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-here.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        moved = await _relocate(client, session_id, other_folder)
        await _resume(client, session_id)
        prompts = await _run_answering(client, session_id, "read it", "deny")
        read = await read_session(client, session_id)

    # Assert
    assert moved.state.session.cwd == str(other_folder)
    [checkpoint] = [
        entry
        for entry in moved.state.history or []
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "relocation"
    ]
    assert checkpoint.details == {
        "cwd": str(other_folder),
        "previousCwd": str(workspace),
    }
    assert _meta(session_folder)["environment"]["working_directory"] == str(
        other_folder
    )
    # The runtime tells the model of the move: no second note waits for it.
    assert _meta(session_folder).get("pending_context_notes", []) == []
    assert prompts == []
    assert read.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent
    assert "Answer like a pirate." in _system_prompt(target_model)
    assert target_model.calls.last.request.headers.get("authorization")


@pytest.mark.asyncio
@pytest.mark.usefixtures("separate_compaction_model", "finished_turn")
async def test_a_closed_move_writes_the_new_folders_compaction_window(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A closed Session moves as an open one does, model settings included."""
    # Prepare
    await stop_session(vibe_client, session_id)
    (other_folder / ".vibe").mkdir(exist_ok=True)
    (other_folder / ".vibe" / "config.toml").write_text(
        tomli_w.dumps({
            "compaction_model": {
                "name": "summary-model",
                "provider": "mistral",
                "alias": "summary",
                "max_context_length": 16_000,
            }
        }),
        encoding="utf-8",
    )
    written: list[Any] = []
    write = _session_api_commands._with_target_model

    def recorded(current: Any, **kwargs: Any) -> Any:
        agent = write(current, **kwargs)
        written.append(agent)
        return agent

    monkeypatch.setattr(_session_api_commands, "_with_target_model", recorded)

    # Do
    async with _another_client(process_services) as client:
        await _relocate(client, session_id, other_folder)

    # Assert
    [moved] = written
    assert moved.compaction_completion["context_window"] == 16_000


@pytest.mark.asyncio
async def test_a_closed_session_with_a_turn_left_running_is_not_moved(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """Refused as a running Turn refuses a move, without carrying the Turn on
    in a process no client follows.
    """
    # Prepare
    started, release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            ),
            backend_contract_mistral_response("carried on"),
        ]
    )
    try:
        await _start_turn(vibe_client, session_id, "hi")
        await asyncio.wait_for(started.wait(), timeout=10)
        await stop_session(vibe_client, session_id)
    finally:
        release.set()
    calls = len(target_model.calls)

    # Do
    async with _another_client(process_services) as client:
        error = await refused(_relocate(client, session_id, other_folder))
        await asyncio.sleep(0.5)

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert len(target_model.calls) == calls
    assert _meta(session_folder)["environment"]["working_directory"] == str(workspace)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_move_survives_a_failed_close(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    other_folder: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The move has landed by the close: a failed close does not undo it."""
    # Prepare
    await stop_session(vibe_client, session_id)

    async def failing_close(self: Any) -> None:
        raise RuntimeError("close failed")

    monkeypatch.setattr(
        _session_api_commands.SessionApiCommands, "close", failing_close
    )

    # Do
    async with _another_client(process_services) as client:
        moved = await _relocate(client, session_id, other_folder)

    # Assert
    assert moved.state.session.cwd == str(other_folder)
    assert _meta(session_folder)["environment"]["working_directory"] == str(
        other_folder
    )


@pytest.mark.asyncio
async def test_a_move_is_refused_while_a_turn_runs(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    other_folder: Path,
    waiting_turn: tuple[str, str],
) -> None:
    # Do
    error = await refused(
        vibe_client.request(
            "session/relocate",
            SessionRelocateParams(session_id=session_id, cwd=str(other_folder)),
        )
    )

    # Assert
    read = await read_session(vibe_client, session_id)
    assert error.code is ProtocolErrorCode.CONFLICT
    assert read.state.session.cwd == str(workspace)


@pytest.mark.asyncio
async def test_a_start_in_a_worktree_is_refused_before_anything_is_made(
    vibe_client: AppServerClient, workspace: Path, tmp_path: Path
) -> None:
    """A target Session cannot move into the worktree, so tools would run outside it."""
    # Do
    error = await refused(
        vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace),
                    worktree=NewWorktreeInput(branch="feature", name="feature"),
                )
            ),
        )
    )

    # Assert
    sessions = tmp_path / "sessions" / "unified"
    assert error.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}
    assert not sessions.exists() or not any(sessions.iterdir())


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_target_session_is_pinned_in_its_metadata(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    process_services: ProcessServices,
) -> None:
    """The target runtime cannot read a closed Session, which a pin needs not."""
    # Prepare
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        pinned = SessionPinResponse.model_validate(
            await client.request(
                "session/pin", SessionPinParams(session_id=session_id, pinned=True)
            )
        )

    # Assert
    meta = _meta(session_folder)
    assert pinned.pinned_at is not None
    assert meta["pinned_at"] is not None
    assert meta["runtime"] == "target"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_target_session_with_unreadable_meta_json_is_refused_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    process_services: ProcessServices,
) -> None:
    """Its folder is unknown, so its tools must not run in the caller's."""
    # Prepare
    await stop_session(vibe_client, session_id)
    (session_folder / "meta.json").write_text("{not json")

    # Do
    async with _another_client(process_services) as client:
        error = await refused(
            client.request(
                "session/resume",
                SessionResumeParams(
                    session_id=session_id,
                    agent_config=AgentConfig(cwd=str(workspace.parent)),
                ),
            )
        )

    # Assert
    assert error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert "has no recorded folder" in error.message


async def _start_with_turn_limit(
    client: AppServerClient, workspace: Path, max_turns: int | None
) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace), auto_approve=True, max_turns=max_turns
                )
            ),
        )
    )
    return started.state.session.id


async def _resume_with_turn_limit(
    client: AppServerClient, session_id: str, workspace: Path, max_turns: int | None
) -> None:
    await client.request(
        "session/resume",
        SessionResumeParams(
            session_id=session_id,
            agent_config=AgentConfig(
                cwd=str(workspace), auto_approve=True, max_turns=max_turns
            ),
        ),
    )


def _two_calls(target_model: respx.Route, build: Callable[..., httpx.Response]) -> None:
    """The next Turn takes two model calls: a command, then the answer."""
    target_model.mock(side_effect=[_bash_call(build, "echo ran"), build("Done")])


async def _last_turn_stop(client: AppServerClient, session_id: str) -> object:
    turns = (await read_session(client, session_id)).state.turns or []
    return (turns[-1].status.value, turns[-1].stop_reason)


@pytest.mark.asyncio
async def test_a_turn_limit_stops_the_turn_on_the_call_past_it(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """``--max-turns 1`` stops after one model call, as on the local runtime."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    _two_calls(target_model, backend_contract_mistral_response)

    # Do
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert target_model.call_count == 1
    assert await _last_turn_stop(vibe_client, session_id) == (
        "completed",
        PublicTurnStopReason.LIMIT,
    )


@pytest.mark.asyncio
async def test_a_resume_with_a_turn_limit_stops_the_turn_on_the_call_past_it(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, None)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    async with _another_client(process_services) as client:
        await _resume_with_turn_limit(client, session_id, workspace, 1)
        await _run_turn(client, session_id, "run it")
        stop = await _last_turn_stop(client, session_id)

    # Assert
    assert target_model.call_count - before == 1
    assert stop == ("completed", PublicTurnStopReason.LIMIT)


@pytest.mark.asyncio
async def test_a_resume_without_a_turn_limit_lifts_the_one_the_start_set(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A resume binds the Session with its own limit, as on the local runtime."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    async with _another_client(process_services) as client:
        await _resume_with_turn_limit(client, session_id, workspace, None)
        await _run_turn(client, session_id, "run it")
        stop = await _last_turn_stop(client, session_id)

    # Assert
    assert target_model.call_count - before == 2
    assert stop == ("completed", None)


@pytest.mark.asyncio
async def test_a_resume_in_the_same_app_server_keeps_an_unchanged_turn_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    await _resume_with_turn_limit(vibe_client, session_id, workspace, 1)
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert target_model.call_count - before == 1
    assert await _last_turn_stop(vibe_client, session_id) == (
        "completed",
        PublicTurnStopReason.LIMIT,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("max_turns", [None, 2], ids=["lifted", "changed"])
async def test_a_resume_in_the_same_app_server_that_changes_the_turn_limit_is_refused(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    max_turns: int | None,
) -> None:
    """The open Session is still bound, with the limit it started with."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")

    # Do
    error = await refused(
        _resume_with_turn_limit(vibe_client, session_id, workspace, max_turns)
    )

    # Assert
    assert error.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}


@pytest.mark.asyncio
async def test_a_resume_after_another_session_took_the_connection_keeps_the_refusal(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Starting another Session closes the first one's view, not its binding."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await _start_with_turn_limit(vibe_client, workspace, None)

    # Do
    error = await refused(
        _resume_with_turn_limit(vibe_client, session_id, workspace, None)
    )

    # Assert
    assert error.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}


@pytest.mark.asyncio
async def test_a_session_still_starting_keeps_its_bound_turn_limit(
    tmp_path: Path,
) -> None:
    """A start binds before the manager lists the Session: another open in
    between must not drop the limit it bound.
    """
    # Prepare
    store = _target_session_store.TargetSessionStore(AsyncMock(), tmp_path)
    store._open["starting"] = _target_session_store._OpenState(
        owner=object(), workspace=tmp_path, turn_limit=1, config=AsyncMock()
    )
    store._bound["starting"] = _target_session_store._BoundConfig(
        turn_limit=1, has_credentials=False
    )

    # Do
    try:
        store._refuse_turn_limit_change("other", None)
        with pytest.raises(SessionBackendError) as refusal:
            store._refuse_turn_limit_change("starting", None)
    finally:
        await store.close()

    # Assert
    assert refusal.value.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}


@pytest.mark.asyncio
async def test_a_turn_limit_change_on_an_open_session_is_refused(
    vibe_client: AppServerClient, session_id: str
) -> None:
    """The target runtime cannot change the limit of a Session it runs."""
    # Do
    error = await refused(
        vibe_client.request(
            "session/settings/update",
            SessionSettingsUpdateParams(session_id=session_id, max_turns=3),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}


@pytest.mark.asyncio
async def test_a_prompt_queued_while_idle_starts_a_turn_that_names_it(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The CLI enqueues every prompt and marks it sent when its Turn starts."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("queued answer"))
    incoming = vibe_client.incoming()

    # Do
    try:
        queued = await _enqueue(vibe_client, session_id, "hi")
        started = await _next_message(incoming, Notification, "turn/started")
    finally:
        await incoming.aclose()
    await until_idle(vibe_client, session_id)

    # Assert
    turn = started.params["turn"]
    assert isinstance(turn, dict)
    assert turn["queueItemId"] == queued.queue_item_id
    assert _texts(await read_session(vibe_client, session_id)) == [
        "hi",
        "queued answer",
    ]


@pytest.mark.asyncio
async def test_a_prompt_queued_while_a_turn_runs_waits_then_starts(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The app server owns the prompt queue on the target runtime too."""
    # Prepare
    _, callback_id = waiting_turn
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("Done"),
            backend_contract_mistral_response("queued answer"),
        ]
    )
    incoming = vibe_client.incoming()

    # Do
    try:
        queued = await _enqueue(vibe_client, session_id, "while busy")
        await vibe_client.request(
            "callback/result", _approval(session_id, callback_id, "approve")
        )
        started = await _next_message(incoming, Notification, "turn/started")
    finally:
        await incoming.aclose()
    await until_idle(vibe_client, session_id)

    # Assert
    assert queued.waits is True
    turn = started.params["turn"]
    assert isinstance(turn, dict)
    assert turn["queueItemId"] == queued.queue_item_id
    texts = _texts(await read_session(vibe_client, session_id))
    assert "while busy" in texts
    assert "queued answer" in texts


@pytest.mark.asyncio
async def test_a_turn_start_while_a_turn_runs_is_a_turn_conflict(
    vibe_client: AppServerClient, session_id: str, waiting_turn: tuple[str, str]
) -> None:
    # Prepare
    turn_id, _ = waiting_turn

    # Do
    error = await refused(_start_turn(vibe_client, session_id, "another"))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {
        "harnessCode": "turn_conflict",
        "details": {"active_turn_id": turn_id},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        pytest.param(
            "turn/steer",
            lambda sid: TurnSteerParams(
                session_id=sid,
                expected_turn_id="another-turn",
                message=[TextContentBlock(text="also this")],
            ),
            id="steer",
        ),
        pytest.param(
            "turn/interrupt",
            lambda sid: TurnInterruptParams(
                session_id=sid, expected_turn_id="another-turn"
            ),
            id="interrupt",
        ),
    ],
)
async def test_a_command_that_names_another_turn_is_stale_and_names_the_active_one(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    # Prepare
    turn_id, _ = waiting_turn

    # Do
    error = await refused(vibe_client.request(method, params(session_id)))

    # Assert
    assert error.code is ProtocolErrorCode.STALE_TURN
    assert error.data == {"activeTurnId": turn_id}


@pytest.mark.asyncio
async def test_an_interrupt_with_no_active_turn_is_a_conflict(
    vibe_client: AppServerClient, session_id: str, finished_turn: str
) -> None:
    # Do
    error = await refused(
        vibe_client.request(
            "turn/interrupt",
            TurnInterruptParams(session_id=session_id, expected_turn_id=finished_turn),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.message == "No active turn"


def _shell(session_id: str, command: str) -> SessionShellCommandParams:
    """A manual ``!`` command, as the CLI sends it."""
    return SessionShellCommandParams(session_id=session_id, command=command)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.parametrize(
    "turned", [False, True], ids=["before any turn", "after a turn"]
)
async def test_a_shell_command_reaches_the_next_turn_without_starting_one(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    turned: bool,
) -> None:
    """As on the local runtime, the output reaches the model with the next prompt."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    if turned:
        await _run_turn(vibe_client, session_id, "hi")
    turns = (await read_session(vibe_client, session_id)).state.turns or []

    # Do
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf marker-1198")
    )
    after = (await read_session(vibe_client, session_id)).state.turns or []
    await _run_turn(vibe_client, session_id, "what did it print?")

    # Assert
    assert len(after) == len(turns)
    sent = target_model.calls.last.request.content.decode()
    assert "Manual `!` command result" in sent
    assert "marker-1198" in sent


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
async def test_a_shell_command_that_mentions_a_file_reaches_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Vibe adds the mentioned file to the context, as on the local runtime."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    (workspace / "notes.md").write_text("marker-in-the-file\n", encoding="utf-8")

    # Do
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf 'see @notes.md'")
    )
    await _run_turn(vibe_client, session_id, "what does it say?")

    # Assert
    sent = target_model.calls.last.request.content.decode()
    assert "see @notes.md" in sent
    assert "marker-in-the-file" in sent


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
async def test_a_shell_command_before_a_close_reaches_the_turn_after_a_reopen(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The command saves the Session it starts, and the target keeps the output."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf marker-1198")
    )
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "what did it print?")

    # Assert
    assert _meta(session_folder)["runtime"] == "target"
    assert "marker-1198" in target_model.calls.last.request.content.decode()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
async def test_a_shell_command_while_a_turn_runs_is_a_turn_conflict(
    vibe_client: AppServerClient, session_id: str, waiting_turn: tuple[str, str]
) -> None:
    """As on the local runtime: the command runs, but its output reaches no model."""
    # Prepare
    turn_id, _ = waiting_turn

    # Do
    error = await refused(
        vibe_client.request(
            "session/shellCommand", _shell(session_id, "printf marker-1198")
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {
        "harnessCode": "turn_conflict",
        "details": {"active_turn_id": turn_id},
    }


@pytest.mark.asyncio
async def test_context_a_client_adds_between_turns_reaches_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await vibe_client.request(
        "session/context/inject",
        ContextInjectParams(
            session_id=session_id, input=[TextContentBlock(text="the build is red")]
        ),
    )
    await _run_turn(vibe_client, session_id, "why?")

    # Assert
    assert "the build is red" in target_model.calls.last.request.content.decode()


@pytest.mark.asyncio
async def test_a_turn_start_that_reuses_a_key_gets_the_first_turn_back(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The target runtime does not compare a repeat's input with the first's."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    first = await _run_turn(vibe_client, session_id, "first", key="key-1")

    # Do
    second = await _start_turn(vibe_client, session_id, "second", key="key-1")

    # Assert
    turns = (await read_session(vibe_client, session_id)).state.turns or []
    assert second == first
    assert [turn.id for turn in turns] == [first]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "ran", "saved"),
    [
        pytest.param("approve", True, False, id="approve"),
        pytest.param("approve_for_session", True, False, id="approve for the session"),
        pytest.param("approve_permanently", True, True, id="approve permanently"),
        pytest.param("deny", False, False, id="deny"),
    ],
)
async def test_each_approval_choice_reaches_the_target(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
    config_dir: Path,
    choice: str,
    ran: bool,
    saved: bool,
) -> None:
    """Only a permanent approval is saved, scoped to the command, as on local."""
    # Prepare
    _, callback_id = waiting_turn

    # Do
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, choice)
    )
    await until_idle(vibe_client, session_id)

    # Assert
    history = (await read_session(vibe_client, session_id)).state.history or []
    assert (workspace / "note.txt").exists() is ran
    [effect] = [entry for entry in history if isinstance(entry, PublicEffectEntry)]
    if ran:
        assert isinstance(effect.state, CompletedEffectState)
    else:
        # Same as a local denial, so a headless run warns about it.
        assert isinstance(effect.state, FailedEffectState)
        assert effect.state.error.code == "tool_denied"
        assert effect.state.approval_source == "user"
    tools = tomllib.loads((config_dir / "config.toml").read_text()).get("tools", {})
    expected = {"bash": {"allowlist_extra": ["echo ran > note.txt"]}} if saved else {}
    assert tools == expected


@pytest.mark.asyncio
async def test_a_session_approval_covers_the_same_command_without_a_prompt(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran >> note.txt"),
            _bash_call(backend_contract_mistral_response, "echo ran >> note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(
        vibe_client, session_id, "write it twice", "approve_for_session"
    )

    # Assert
    assert len(prompts) == 1
    assert (workspace / "note.txt").read_text() == "ran\nran\n"


_APPROVAL_MODES = ["ask", "accept-edits", "smart-approve", "auto-approve"]


def _set_bash(config_dir: Path, **settings: object) -> None:
    """Set ``[tools.bash]``; before the app server starts, which reads it then."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.setdefault("tools", {}).setdefault("bash", {}).update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def bash_never(config_dir: Path) -> None:
    """``bash`` set to ``never``."""
    _set_bash(config_dir, permission="never")


@pytest.fixture
def touch_denylisted(config_dir: Path) -> None:
    """``touch`` on the bash denylist."""
    _set_bash(config_dir, denylist=["touch"])


async def _start_in_mode(client: AppServerClient, workspace: Path, mode: str) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), approval_policy=mode)
            ),
        )
    )
    return started.state.session.id


async def _only_effect(client: AppServerClient, session_id: str) -> PublicEffectEntry:
    read = await read_session(client, session_id)
    [effect] = [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicEffectEntry)
    ]
    return effect


def _tool_result_the_model_read(route: respx.Route) -> str:
    request = json.loads(route.calls[1].request.content)
    [result] = [m for m in request["messages"] if m["role"] == "tool"]
    return str(result["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _APPROVAL_MODES)
@pytest.mark.parametrize(
    ("tool", "arguments", "sensitive"),
    [
        pytest.param(
            "read_file", {"path": "note.txt"}, False, id="a file the rules allow"
        ),
        pytest.param("read_file", {"path": ".env"}, True, id="a sensitive file"),
        pytest.param("bash", {"command": "cat .env"}, True, id="a shell read of .env"),
    ],
)
async def test_vibes_rules_decide_whether_a_read_asks(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    mode: str,
    tool: str,
    arguments: dict[str, Any],
    sensitive: bool,
) -> None:
    """The runtime asks about every read; the gate shows only what Vibe asks.

    ``.env`` matches the default sensitive patterns. Auto-approve asks nothing,
    as on a local Session. Smart Approve does not run on a target Session yet,
    so it asks as "ask" does.
    """
    # Prepare
    (workspace / "note.txt").write_text("hello")
    (workspace / ".env").write_text("SECRET=1")
    session_id = await _start_in_mode(vibe_client, workspace, mode)
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, tool, arguments),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")

    # Assert
    effect = await _only_effect(vibe_client, session_id)
    prompted = sensitive and mode != "auto-approve"
    assert len(prompts) == int(prompted)
    expected = FailedEffectState if prompted else CompletedEffectState
    assert isinstance(effect.state, expected)
    assert (await read_session(vibe_client, session_id)).state.active_callbacks == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _APPROVAL_MODES)
async def test_a_never_tool_is_refused_in_every_mode(
    bash_never: None,
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    mode: str,
) -> None:
    """Without a prompt. Unlike a local Session, auto-approve refuses it too:
    the approval gate never lets auto-approve override a refusal.
    """
    # Prepare
    session_id = await _start_in_mode(vibe_client, workspace, mode)
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "write it", "approve")

    # Assert
    effect = await _only_effect(vibe_client, session_id)
    assert prompts == []
    assert not (workspace / "note.txt").exists()
    assert isinstance(effect.state, FailedEffectState)
    assert effect.state.error.code == "tool_denied"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _APPROVAL_MODES)
async def test_a_denylisted_command_is_refused_in_every_mode(
    touch_denylisted: None,
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    mode: str,
) -> None:
    """Without a prompt, and the model reads why. Unlike a local Session,
    auto-approve refuses it too: the approval gate never lets auto-approve
    override a refusal.
    """
    # Prepare
    session_id = await _start_in_mode(vibe_client, workspace, mode)
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "touch denied.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "touch it", "approve")

    # Assert
    effect = await _only_effect(vibe_client, session_id)
    assert prompts == []
    assert not (workspace / "denied.txt").exists()
    assert isinstance(effect.state, FailedEffectState)
    assert effect.state.error.code == "tool_denied"
    assert "matches denylist pattern 'touch'" in _tool_result_the_model_read(
        target_model
    )


@pytest.mark.asyncio
async def test_auto_approve_runs_a_command_without_a_prompt(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(
        vibe_client, started.state.session.id, "write it", "deny"
    )

    # Assert
    assert prompts == []
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_switching_to_auto_approve_after_a_turn_stops_the_prompts(
    vibe_client: AppServerClient,
    session_id: str,
    finished_turn: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(
            session_id=session_id, approval_policy="auto-approve"
        ),
    )
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "write it", "deny")

    # Assert
    assert prompts == []
    assert (workspace / "note.txt").exists()


async def _prompts_after_resume(
    process_services: ProcessServices,
    session_id: str,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
) -> list[str]:
    """Resume the Session in another app server and run a ``bash`` call there."""
    target_model.mock(
        side_effect=[_bash_call(build, "echo ran > note.txt"), build("Done")]
    )
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        return await _run_answering(client, session_id, "write it", "deny")


@pytest.mark.asyncio
async def test_a_target_session_started_with_auto_approve_keeps_it_on_resume(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)

    # Do
    prompts = await _prompts_after_resume(
        process_services, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert prompts == []
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_a_failed_first_pins_write_leaves_the_session_running(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next Turn runs, and its pin write saves what the first one missed."""
    # Prepare
    write = _target_session_pins.atomic_replace
    failed: list[Path] = []

    async def fail_once(path: Path, content: str) -> None:
        if not failed:
            failed.append(path)
            raise OSError("disk full")
        await write(path, content)

    monkeypatch.setattr(_target_session_pins, "atomic_replace", fail_once)
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await _run_turn(vibe_client, session_id, "hi")
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert failed
    read = await read_session(vibe_client, session_id)
    assert _texts(read) == ["hi", "Done", "again", "Done"]
    pins = json.loads(failed[0].read_text())
    assert pins["agent_name"] == "auto-approve"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_custom_agent_and_its_approval_policy_are_kept_on_resume(
    vibe_client: AppServerClient,
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The agent pin restores the agent the target runs, model included."""
    # Prepare
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "reviewer.toml").write_text(
        'display_name = "Reviewer"\nactive_model = "alternate"\n', encoding="utf-8"
    )
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace), agent="reviewer", approval_policy="auto-approve"
                )
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    before = (await read_session(vibe_client, session_id)).state.session
    model_before = _sent_model(target_model)
    await stop_session(vibe_client, session_id)
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        resumed = SessionResumeResponse.model_validate(
            await _resume(client, session_id)
        ).state.session
        prompts = await _run_answering(client, session_id, "write it", "deny")

    # Assert
    assert before.agent is not None and before.approval_policy is not None
    assert (before.agent.name, before.approval_policy.name) == (
        "reviewer",
        "auto-approve",
    )
    assert (resumed.agent, resumed.approval_policy, resumed.model) == (
        before.agent,
        before.approval_policy,
        before.model,
    )
    assert prompts == []
    assert model_before == _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize("named_in", ["spawnedBySessionId", "startedBySessionId"])
async def test_a_session_a_stopped_starter_asked_for_runs_its_saved_policy(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    named_in: str,
) -> None:
    """Started in another app server, as Desktop's pool may, the Session runs
    the policy its starter saved: auto-approve here, as from a local starter.
    A client from before ``spawnedBySessionId`` names only ``startedBySessionId``.
    """
    # Prepare
    if runtime == "local":
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME")
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    starter = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, starter, "hi")
    await stop_session(vibe_client, starter)
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        child = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams.model_validate({
                    "agentConfig": {"cwd": str(workspace)},
                    named_in: starter,
                }),
            )
        ).state.session.id
        prompts = await _run_answering(client, child, "write it", "deny")
        policy = (await read_session(client, child)).state.session.approval_policy

    # Assert
    assert policy is not None and policy.name == "auto-approve"
    assert prompts == []
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_an_approval_policy_picked_after_the_start_is_kept_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(
            session_id=session_id, approval_policy="auto-approve"
        ),
    )
    await stop_session(vibe_client, session_id)

    # Do
    prompts = await _prompts_after_resume(
        process_services, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert prompts == []
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_switching_back_to_ask_after_auto_approve_asks_again(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    switched = RuntimeMutationResponse.model_validate(
        await vibe_client.request(
            "session/approvalPolicy/update",
            ApprovalPolicySwitchParams(session_id=session_id, approval_policy="ask"),
        )
    )
    prompts = await _run_answering(vibe_client, session_id, "write it", "deny")

    # Assert
    assert switched.status == RuntimeMutationStatus.APPLIED
    assert len(prompts) == 1
    assert not (workspace / "note.txt").exists()


@pytest.fixture
def reviewer_agent(config_dir: Path) -> None:
    """An agent with its own instructions, added before the app server starts."""
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "reviewer.toml").write_text(
        'display_name = "Reviewer"\ninstructions = "Review the code."\n',
        encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_switching_agents_is_refused(
    vibe_client: AppServerClient, session_id: str
) -> None:
    """The Session would keep the instructions and tools it started with."""
    # Do
    error = await refused(
        vibe_client.request(
            "session/agent/update",
            AgentSwitchParams(session_id=session_id, agent_name="reviewer"),
        )
    )
    kept = RuntimeMutationResponse.model_validate(
        await vibe_client.request(
            "session/agent/update",
            AgentSwitchParams(session_id=session_id, agent_name="default"),
        )
    )

    # Assert
    assert error.code == ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}
    assert kept.runtime.active_agent.name == "default"


@pytest.fixture
def smart_approve_default(config_dir: Path) -> None:
    """Smart Approve offered and the default policy, before the app server starts."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["smart_approve_available"] = True
    config["default_approval_policy"] = "smart-approve"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_default")
async def test_a_session_that_would_start_in_smart_approve_continues_in_ask(
    vibe_client: AppServerClient, session_id: str
) -> None:
    """Its gate runs no classifier: it would ask for every call while showing
    Smart Approve on.
    """
    # Do
    read = await read_session(vibe_client, session_id)

    # Assert
    assert read.state.session.approval_policy is not None
    assert read.state.session.approval_policy.name == "ask"


@pytest.mark.asyncio
async def test_smart_approve_is_refused(
    vibe_client: AppServerClient, session_id: str
) -> None:
    """The target's approval gate runs no classifier: it would ask for every
    call while the client shows Smart Approve on.
    """
    # Do
    error = await refused(
        vibe_client.request(
            "session/approvalPolicy/update",
            ApprovalPolicySwitchParams(
                session_id=session_id, approval_policy="smart-approve"
            ),
        )
    )

    # Assert
    assert error.code == ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}


@pytest.mark.asyncio
async def test_cancelling_the_turn_from_an_approval_stops_it(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
) -> None:
    # Prepare
    _, callback_id = waiting_turn

    # Do
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "cancel_turn")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    turns = (await read_session(vibe_client, session_id)).state.turns or []
    assert not (workspace / "note.txt").exists()
    assert turns[-1].status.value == "interrupted"


@pytest.mark.asyncio
async def test_an_answer_the_target_rejects_is_invalid_and_a_corrected_one_is_accepted(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
) -> None:
    # Prepare
    _, callback_id = waiting_turn
    # Not a Vibe approval, so it reaches the target with an unknown scope.
    rejected = CallbackResultParams(
        session_id=session_id,
        result=CallbackResult(
            callback_id=callback_id, output={"decision": "allow", "scope": "always"}
        ),
    )

    # Do
    error = await refused(vibe_client.request("callback/result", rejected))
    still_open = (await read_session(vibe_client, session_id)).state.active_callbacks
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert [callback.callback_id for callback in still_open] == [callback_id]
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_another_answer_to_an_answered_callback_is_accepted_and_ignored(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
) -> None:
    # Prepare
    _, callback_id = waiting_turn
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "deny")
    )
    await until_idle(vibe_client, session_id)

    # Do
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )

    # Assert
    assert not (workspace / "note.txt").exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("waiting_turn")
async def test_an_answer_to_a_callback_the_target_does_not_know_is_an_internal_error(
    vibe_client: AppServerClient, session_id: str
) -> None:
    """A known gap: the target's refusal is untyped, so Vibe cannot say not found."""
    # Do
    error = await refused(
        vibe_client.request(
            "callback/result", _approval(session_id, str(uuid.uuid4()), "approve")
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.INTERNAL_ERROR


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_an_open_target_session_is_archived_and_keeps_running(
    vibe_client: AppServerClient, session_id: str, session_folder: Path
) -> None:
    """Archiving only rewrites the app server's ``meta.json``."""
    # Do
    await vibe_client.request(
        "session/archive", SessionArchiveParams(session_id=session_id, archived=True)
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    meta = _meta(session_folder)
    assert meta["archived_at"] is not None
    assert meta["runtime"] == "target"
    assert _texts(await read_session(vibe_client, session_id)) == [
        "hi",
        "Done",
        "again",
        "Done",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        pytest.param(
            "session/fork",
            lambda sid: SessionForkParams(source_session_id=sid),
            id="fork",
        ),
        pytest.param(
            "session/rename",
            lambda sid: SessionTitleUpdateParams(session_id=sid, title="new"),
            id="rename",
        ),
        pytest.param(
            "session/context/inject",
            lambda sid: ContextInjectParams(
                session_id=sid, input=[TextContentBlock(text="note")], as_message=True
            ),
            id="context message",
        ),
        pytest.param(
            "session/history/clear",
            lambda sid: SessionHistoryClearParams(session_id=sid),
            id="clear",
        ),
        pytest.param(
            "session/move",
            lambda sid: SessionMoveParams(
                session_id=sid, project=SessionMoveToNoProject()
            ),
            id="move",
        ),
        pytest.param(
            "session/rewind",
            lambda sid: SessionRewindParams(
                session_id=sid, entry_id="entry", inplace=True
            ),
            id="rewind",
        ),
        pytest.param(
            "session/rewind",
            lambda sid: SessionRewindParams(session_id=sid, entry_id="entry"),
            id="rewind to a fork",
        ),
        pytest.param(
            "session/rewind/read",
            lambda sid: SessionRewindReadParams(session_id=sid, entry_id="entry"),
            id="rewind read",
        ),
    ],
)
@pytest.mark.usefixtures("finished_turn")
async def test_an_operation_not_routed_to_the_target_yet_is_refused(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    """Refused rather than sent to the local runtime, and the Session is kept."""
    # Do
    error = await refused(vibe_client.request(method, params(session_id)))

    # Assert
    assert error.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}
    assert (session_folder / "meta.json").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        pytest.param(
            "session/read", lambda sid: SessionReadParams(session_id=sid), id="read"
        ),
        pytest.param(
            "session/archive",
            lambda sid: SessionArchiveParams(session_id=sid, archived=True),
            id="archive",
        ),
    ],
)
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_target_session_is_refused_where_only_its_files_are_read(
    vibe_client: AppServerClient,
    session_id: str,
    process_services: ProcessServices,
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    """Another app server has no adapter for it, which the target needs to read it."""
    # Prepare
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        error = await refused(client.request(method, params(session_id)))

    # Assert
    assert error.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}


@pytest.mark.asyncio
async def test_a_target_session_gets_a_generated_title(
    config_dir: Path,
    tmp_path: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Written to the target runtime through its catalog."""
    # Prepare
    monkeypatch.delenv("VIBE_TEST_DISABLE_AUTO_TITLE", raising=False)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"]["generate_titles"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    monkeypatch.setattr(
        "vibe.app_server._session_titler.run_utility_completion",
        AsyncMock(return_value="Flaky login test"),
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    # Titles are for interactive clients only.
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
        client_info=ClientInfo(name="vibe-cli", version="0", entrypoint="cli"),
    )

    # Do
    try:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(client, session_id, "fix the flaky login test")
        async with asyncio.timeout(10):
            while (await read_session(client, session_id)).state.session.title is None:
                await asyncio.sleep(0.05)
        read = await read_session(client, session_id)
    finally:
        await client.close()

    # Assert
    assert read.state.session.title == "Flaky login test"
    meta = json.loads(
        (tmp_path / "sessions" / "unified" / session_id / "meta.json").read_text()
    )
    assert meta["title_source"] == "auto"


_DEV_SERVER = "printf 'ready on :3000\\n'; sleep 30"


def _start_process_call(
    build: Callable[..., httpx.Response], command: str = _DEV_SERVER
) -> httpx.Response:
    """A model answer whose program starts ``command`` in the background."""
    return _tool_call(
        build,
        "run_typescript",
        {
            "code": f"return await tools.process.start({{command: {json.dumps(command)}}});"
        },
    )


async def _start_auto_approved(client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    return started.state.session.id


@pytest_asyncio.fixture
async def process_session(
    vibe_client: AppServerClient, workspace: Path
) -> AsyncIterator[str]:
    """An auto-approved target Session, deleted afterwards: the delete stops its
    process server, which the test app server's close leaves running.
    """
    session_id = await _start_auto_approved(vibe_client, workspace)
    yield session_id
    await vibe_client.request(
        "session/delete", SessionDeleteParams(session_id=session_id)
    )


async def _process_output(
    client: AppServerClient,
    session_id: str,
    process_id: str,
    *,
    cursor: int = 0,
    from_end: bool = False,
) -> BackgroundProcessOutputAvailableResponse:
    return BackgroundProcessOutputAvailableResponse.model_validate(
        await client.request(
            "session/backgroundProcess/output",
            BackgroundProcessOutputParams(
                session_id=session_id,
                process_id=process_id,
                from_end=from_end,
                cursor=cursor,
                wait_ms=1_000,
                max_bytes=64_000,
            ),
        )
    )


@pytest.mark.asyncio
async def test_a_process_the_agent_starts_is_listed_followed_and_stopped(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    session_id = process_session
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Started"),
            backend_contract_mistral_response("Stopped"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start the dev server")

    # Do
    [listed] = (await read_session(vibe_client, session_id)).state.background_processes
    output = b""
    cursor = 0
    async with asyncio.timeout(10):
        while b"ready" not in output:
            page = await _process_output(
                vibe_client,
                session_id,
                listed.process_id,
                cursor=cursor,
                from_end=cursor == 0,
            )
            output += base64.b64decode(page.output_base64)
            cursor = page.next_cursor
    stopped = BackgroundProcessStopResponse.model_validate(
        await vibe_client.request(
            "session/backgroundProcess/stop",
            BackgroundProcessStopParams(
                session_id=session_id, process_id=listed.process_id
            ),
        )
    )
    # The runtime tells the agent the process ended; the Session goes on.
    await _run_turn(vibe_client, session_id, "is it stopped?")
    read = await read_session(vibe_client, session_id)

    # Assert
    assert (listed.command, listed.status) == (_DEV_SERVER, "running")
    assert output == b"ready on :3000\r\n"
    assert stopped.status == "stopped"
    assert [process.status for process in read.state.background_processes] == [
        "stopped"
    ]
    assert _texts(read)[-2:] == ["is it stopped?", "Stopped"]


@pytest.mark.asyncio
async def test_a_read_from_the_end_gets_the_newest_output_and_a_read_how_far_behind_it_is(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """More output than a page: the newest page, as on a local Session, and a
    reader at the start sees more is waiting.

    It also pins what the app server assumes of the target runtime's output
    stream: a chunk cut at the page size, and a cursor that is a byte offset.
    With a smaller page, the read from the end stops at the oldest output and
    never sees ``END``; with another cursor, the byte cursors differ.
    """
    # Prepare
    session_id = process_session
    command = "head -c 200000 /dev/zero | tr '\\0' a; printf END; sleep 30"
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Started"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start it")
    [process] = (await read_session(vibe_client, session_id)).state.background_processes

    # Do
    async with asyncio.timeout(10):
        while not base64.b64decode(
            (
                latest := await _process_output(
                    vibe_client, session_id, process.process_id, from_end=True
                )
            ).output_base64
        ).endswith(b"END"):
            await asyncio.sleep(0.05)
    first = await _process_output(vibe_client, session_id, process.process_id)

    # Assert
    assert (latest.next_cursor, latest.bytes_available) == (200_003, 200_003)
    assert len(base64.b64decode(latest.output_base64)) == 64_000
    assert latest.has_more
    assert first.next_cursor == 64_000
    assert first.bytes_available > first.next_cursor
    assert first.has_more


@pytest.mark.asyncio
async def test_a_read_from_the_end_stopped_by_its_time_limit_shows_newer_output_waits(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    session_id = process_session
    command = "head -c 200000 /dev/zero | tr '\\0' a; printf END; sleep 30"
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Started"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start it")
    [process] = (await read_session(vibe_client, session_id)).state.background_processes
    async with asyncio.timeout(10):
        while not base64.b64decode(
            (
                await _process_output(
                    vibe_client, session_id, process.process_id, from_end=True
                )
            ).output_base64
        ).endswith(b"END"):
            await asyncio.sleep(0.05)
    monkeypatch.setattr("vibe.app_server._target_runtime_session._READ_LIMIT_S", 0.0)

    # Do
    cut = await _process_output(
        vibe_client, session_id, process.process_id, from_end=True
    )

    # Assert
    assert not base64.b64decode(cut.output_base64).endswith(b"END")
    assert cut.bytes_available > cut.next_cursor


@pytest.mark.asyncio
async def test_reads_of_a_process_that_writes_without_pause_return_at_once(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A read stops once it has the output written: new output keeps coming."""
    # Prepare
    session_id = process_session
    command = "while :; do echo tick; sleep 0.02; done"
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Started"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start it")
    [process] = (await read_session(vibe_client, session_id)).state.background_processes
    loop = asyncio.get_running_loop()

    # Do
    started = loop.time()
    latest = await _process_output(
        vibe_client, session_id, process.process_id, from_end=True
    )
    following = await _process_output(
        vibe_client, session_id, process.process_id, cursor=latest.next_cursor
    )
    took = loop.time() - started

    # Assert
    assert took < 2
    assert following.next_cursor > latest.next_cursor


@pytest.mark.asyncio
async def test_stopping_a_process_the_session_does_not_have_is_not_found(
    vibe_client: AppServerClient, session_id: str, finished_turn: str
) -> None:
    # Do
    error = await refused(
        vibe_client.request(
            "session/backgroundProcess/stop",
            BackgroundProcessStopParams(session_id=session_id, process_id="missing"),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_background_processes_turned_off_in_vibe_start_none(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> None:
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["enable_background_processes"] = False
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        session_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, session_id, "start the dev server")
        read = await read_session(client, session_id)

    # Assert
    assert read.state.background_processes == []


@pytest.mark.asyncio
async def test_a_session_saved_before_background_processes_reopens_without_them(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sessions started before background processes have programmatic tool
    calling off. Their reopen binds the process tools, and the runtime keeps
    them out of the Session.
    """
    # Prepare
    current = _target_session_store._agent_config

    def before_processes(*args: Any, **kwargs: Any) -> Any:
        agent, provider = current(*args, **kwargs)
        builtins = type(agent.builtins)(
            skills=False, subagents=False, programmatic_tool_calling=False
        )
        return (
            agent.model_copy(update={"builtins": builtins, "subagent_policy": None}),
            provider,
        )

    monkeypatch.setattr(_target_session_store, "_agent_config", before_processes)
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first"),
            _start_process_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    session_id = await _start_auto_approved(vibe_client, workspace)
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    monkeypatch.setattr(_target_session_store, "_agent_config", current)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "start the dev server")
        read = await read_session(client, session_id)
        await client.request(
            "session/delete", SessionDeleteParams(session_id=session_id)
        )

    # Assert
    sent = json.loads(target_model.calls[1].request.content)
    tools = [tool["function"]["name"] for tool in sent.get("tools", [])]
    assert "run_typescript" not in tools
    assert read.state.background_processes == []


@pytest.mark.asyncio
async def test_the_target_history_shows_which_message_started_and_steered_the_turn(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
) -> None:
    """*Prepare*: A target-runtime Session whose Turn waits for an approval.
    *Do*: Steer the Turn through Vibe with a client entry ID, approve, and
        read the Session's history once the Turn finishes.
    *Assert*: The public history shows the message that started the Turn as
        ``turn_start``, the steer with its client ID as ``turn_steer``, and
        the model's answers as ``harness``; the model call after the steer
        names the steer's message.
    """
    # Prepare
    turn_id, callback_id = waiting_turn

    # Do
    await vibe_client.request(
        "turn/steer",
        TurnSteerParams(
            session_id=session_id,
            expected_turn_id=turn_id,
            message=[TextContentBlock(text="also this")],
            client_user_message_id="steer-1",
        ),
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    read = await read_session(vibe_client, session_id)

    # Assert
    history = read.state.history or []
    users = [
        (entry.id, entry.text, entry.source)
        for entry in history
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert users[0][1:] == ("write it", "turn_start")
    assert users[1:] == [("steer-1", "also this", "turn_steer")]
    assert {
        entry.source
        for entry in history
        if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
    } == {"harness"}
    assert _sent_message_ids(target_model)[-1] == "steer-1"


async def _streamed_effect(incoming: AsyncIterator[object]) -> dict[str, Any]:
    """The first effect to complete, rebuilt from the stream as `--output streaming` does."""
    pending: dict[str, Any] = {}
    while True:
        message = await anext(incoming)
        if not isinstance(message, Notification):
            continue
        if message.method == "history/entryAdded":
            entry = message.params["entry"]
        elif message.method == "history/entryUpdated":
            update = HistoryEntryUpdatedParams.model_validate(message.params)
            if update.entry_id not in pending:
                continue
            entry = apply_json_patch(pending[update.entry_id], update.patch)
        else:
            continue
        assert isinstance(entry, dict)
        if entry["type"] == "effect" and entry["generationStatus"] == "completed":
            return entry
        pending[str(entry["id"])] = entry


@pytest.mark.parametrize(("exit_code", "status"), [(0, "completed"), (3, "failed")])
@pytest.mark.asyncio
async def test_a_commands_output_reaches_the_history_list_and_the_stream(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    exit_code: int,
    status: str,
) -> None:
    """Headless `--output json` prints the history list; `--output streaming`,
    the streamed entries. Both carry the command's output, as on the local
    runtime, even when the command fails.
    """
    # Prepare
    session_id = await _start_auto_approved(vibe_client, workspace)
    command = f"echo out; echo err >&2; exit {exit_code}"
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Done"),
        ]
    )
    incoming = vibe_client.incoming()
    streaming = asyncio.create_task(_streamed_effect(incoming))

    # Do
    try:
        await _run_turn(vibe_client, session_id, "run it")
        streamed = await asyncio.wait_for(streaming, timeout=10)
    finally:
        streaming.cancel()
        await incoming.aclose()
    listed = await vibe_client.request(
        "session/history/list", SessionHistoryListParams(session_id=session_id)
    )

    # Assert
    assert isinstance(listed, dict)
    [effect] = [entry for entry in listed["items"] if entry["type"] == "effect"]
    for state in (effect["state"], streamed["state"]):
        assert (state["status"], state["outputText"]) == (status, "out\nerr\n")
        assert state["output"]["stderr"] == "err\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.start_turn(object(), content_meta={"k": "v"}),
        lambda s: s.start_scheduled_turn(object(), "loop", content_meta={"k": "v"}),
        lambda s: s.steer_turn(object(), content_meta={"k": "v"}),
        lambda s: s.inject_context(object(), content_meta={"k": "v"}),
    ],
)
async def test_input_with_content_meta_is_refused_as_unsupported_on_a_target_session(
    call: Callable[[Any], Any], tmp_path: Path
) -> None:
    session = TargetRuntimeSession(
        cast(Any, object()),
        cwd=str(tmp_path),
        ephemeral=False,
        started_by_session_id=None,
        ended_left_turn=False,
        on_shutdown=lambda: None,
        derived=cast(Any, object()),
        provider=None,
        pins=cast(Any, None),
        observations=cast(Any, object()),
    )

    with pytest.raises(SessionBackendError) as raised:
        await call(session)

    assert raised.value.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}


def _spawn_call(
    build: Callable[..., httpx.Response],
    *,
    name: str = "helper",
    message: str = "child task",
    extra: str = 'instructions:"You help."',
) -> httpx.Response:
    """A model answer whose program spawns a subagent and returns its handle."""
    return _tool_call(
        build,
        "run_typescript",
        {
            "code": "return await tools.agents.spawn("
            f"{{{extra},name:{json.dumps(name)},message:{json.dumps(message)}}});"
        },
    )


def _is_child_call(request: httpx.Request, message: str = "child task") -> bool:
    messages = json.loads(request.content)["messages"]
    return any(
        item.get("role") == "user" and message in str(item.get("content"))
        for item in messages
    )


def _user_texts(request: httpx.Request) -> list[str]:
    return [
        "".join(str(part.get("text", "")) for part in content)
        if isinstance(content := item["content"], list)
        else str(content)
        for item in json.loads(request.content)["messages"]
        if item.get("role") == "user"
    ]


def _root_calls(model: respx.Route) -> list[str]:
    return [
        call.request.content.decode()
        for call in model.calls
        if not _is_child_call(call.request)
    ]


def _has_tool_result(request: httpx.Request) -> bool:
    messages = json.loads(request.content)["messages"]
    return any(item.get("role") == "tool" for item in messages)


@pytest.mark.asyncio
async def test_a_plain_subagent_runs_and_the_client_follows_it(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    child_started, child_release = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=child_release
            )
        if any("meanwhile" in text for text in _user_texts(request)):
            return backend_contract_mistral_response("root again")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)
    # The root is idle while its subagent runs a Turn: it takes context, then
    # another Turn.
    await vibe_client.request(
        "session/context/inject",
        ContextInjectParams(
            session_id=session_id, input=[TextContentBlock(text="the build is red")]
        ),
    )
    await _run_turn(vibe_client, session_id, "meanwhile")
    root_while_child_runs = await read_session(vibe_client, session_id)
    child_release.set()
    waited = await vibe_client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )
    statuses: list[str] = []
    async with asyncio.timeout(5):
        while "idle" not in statuses:
            message = await anext(incoming)
            if getattr(message, "method", None) == "session/childSessionUpdated":
                params = cast(Any, message).params
                statuses.append(params["childSession"]["status"]["type"])
    await incoming.aclose()

    # Assert
    assert _texts(root_while_child_runs)[-1] == "root again"
    assert "the build is red" in _root_calls(target_model)[-1]
    assert root_while_child_runs.state.session.status.type != "running"
    assert waited == {"settled": True, "running": []}
    assert statuses[0] == "running"


@pytest.mark.asyncio
async def test_a_subagents_turn_is_tree_work_not_the_roots_turn(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root's Turn state comes from the root alone, and a subagent's Turn
    keeps the tree from being released while the root waits.
    """
    # Prepare
    opened = _record_opened_sessions(monkeypatch)
    child_started, child_release = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=child_release
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    session_id = started.state.session.id
    [session] = opened

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)
    async with asyncio.timeout(5):
        while not session.has_subagent_turn_work:
            await asyncio.sleep(0.02)
    # A wait that times out reads the running subagent.
    timed_out = await vibe_client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 50}
    )
    while_child_runs = (session.active_turn_id, session.has_turn_work)
    child_release.set()
    await vibe_client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )
    async with asyncio.timeout(5):
        while session.has_subagent_turn_work:
            await asyncio.sleep(0.02)

    # Assert
    assert timed_out["settled"] is False
    assert while_child_runs == (None, False)
    assert session.active_turn_id is None


async def _settled(client: AppServerClient, session_id: str) -> None:
    waited = await client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )
    assert waited == {"settled": True, "running": []}


@pytest.mark.asyncio
async def test_a_subagent_runs_under_its_roots_turn_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """``--max-turns 1`` stops the subagent's Turn on its second call too."""

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    child_calls = [call for call in target_model.calls if _is_child_call(call.request)]
    assert len(child_calls) == 1


@pytest.mark.asyncio
async def test_a_subagent_calls_the_model_with_its_roots_credential(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key only Vibe reads, as one from the keyring, reaches the subagent's
    calls too: the target runtime never reads it from the environment.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY")
    monkeypatch.setattr(
        api_keys,
        "get_api_key_from_keyring",
        lambda env_key, **_: "keyring-key" if env_key == "MISTRAL_API_KEY" else None,
    )

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    [child_call] = [call for call in target_model.calls if _is_child_call(call.request)]
    assert child_call.request.headers["authorization"] == "Bearer keyring-key"


def _offers_subagents(request: httpx.Request) -> bool:
    return "agents.list_configs" in request.content.decode()


@pytest.mark.asyncio
async def test_a_session_saved_before_subagents_reopens_without_them(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runtime keeps the Agent a Session started with: one saved with
    subagents off keeps them off, and a new one has them.
    """
    # Prepare
    current = _target_session_store._agent_config

    def before_subagents(*args: Any, **kwargs: Any) -> Any:
        agent, provider = current(*args, **kwargs)
        builtins = agent.builtins.model_copy(update={"subagents": False})
        return (
            agent.model_copy(update={"builtins": builtins, "subagent_policy": None}),
            provider,
        )

    monkeypatch.setattr(_target_session_store, "_agent_config", before_subagents)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    saved_id = await _start_auto_approved(vibe_client, workspace)
    await _run_turn(vibe_client, saved_id, "hi")
    await stop_session(vibe_client, saved_id)
    monkeypatch.setattr(_target_session_store, "_agent_config", current)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, saved_id)
        await _run_turn(client, saved_id, "again")
        reopened = target_model.calls.last.request
        new_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, new_id, "hi")
        new = target_model.calls.last.request

    # Assert
    assert not _offers_subagents(reopened)
    assert _offers_subagents(new)


@pytest.mark.parametrize(("choice", "ran"), [("approve", True), ("deny", False)])
@pytest.mark.asyncio
async def test_a_subagents_approval_prompts_the_client_and_its_answer_applies(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    choice: str,
    ran: bool,
) -> None:
    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran > child.txt")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()

    # Do
    try:
        await _run_turn(vibe_client, session_id, "delegate")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback = CallbackCallParams.model_validate(request.params).callback
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        await vibe_client.request(
            "callback/result",
            _approval(callback.session_id, callback.callback_id, choice),
        )
        await _settled(vibe_client, session_id)
    finally:
        await incoming.aclose()

    # Assert
    assert callback.session_id != session_id
    assert (workspace / "child.txt").exists() is ran


@pytest.mark.asyncio
async def test_interrupting_the_subagents_stops_a_running_one(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As ``vibe -p`` stops them when its run stops."""
    # Prepare
    child_started, never = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=never
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)

    # Do
    interrupted = await vibe_client.request(
        "session/subagents/interrupt", {"sessionId": session_id, "reason": "stop"}
    )
    await _settled(vibe_client, session_id)

    # Assert
    [result] = interrupted["results"]
    assert result["name"] == "helper"
    assert result["outcome"] == "interrupted"


@pytest.mark.asyncio
async def test_a_reopened_tree_brings_its_subagents_back_and_its_delete_removes_them(
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A subagent's saved files are not a Session of the listing."""

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    [child] = (await read_session(vibe_client, session_id)).state.child_sessions
    sessions = tmp_path / "sessions" / "unified"
    assert (sessions / child.id / "target" / "session.json").is_file()
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        listed = await client.request("session/list", {})
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)
        await client.request(
            "session/delete", SessionDeleteParams(session_id=session_id)
        )

    # Assert
    assert child.id not in [item["id"] for item in listed["items"]]
    assert [item.id for item in reopened.state.child_sessions] == [child.id]
    assert not (sessions / child.id).exists()


@pytest.mark.parametrize(
    "late", ["slow list", "failed list", "failed read", "failed adoption"]
)
@pytest.mark.asyncio
async def test_a_subagents_approval_reaches_the_client_when_it_is_followed_late(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    late: str,
) -> None:
    """The subagent asks before the app server follows it: its read, not its
    stream, holds the approval. A failed list, read or adoption is tried again
    at the next batch.
    """
    # Prepare
    listed, added = SessionApiStreams.unfollowed_children, SessionApiStreams.add_child
    adopted = SessionApiPath._adopt_child
    calls: list[None] = []
    reads: list[None] = []
    adoptions: list[None] = []

    async def late_list(streams: SessionApiStreams) -> list[str]:
        calls.append(None)
        if late == "failed list" and len(calls) == 1:
            raise RuntimeError("list failed")
        await asyncio.sleep(1.0 if late == "slow list" else 0)
        return await listed(streams)

    async def late_read(streams: SessionApiStreams, child_id: str, *args: Any) -> Any:
        reads.append(None)
        if late == "failed read" and len(reads) == 1:
            raise RuntimeError("read failed")
        return await added(streams, child_id, *args)

    async def late_adoption(path: SessionApiPath, child_id: str, *args: Any) -> None:
        adoptions.append(None)
        if late == "failed adoption" and len(adoptions) == 1:
            raise RuntimeError("adoption failed")
        await adopted(path, child_id, *args)

    monkeypatch.setattr(SessionApiStreams, "unfollowed_children", late_list)
    monkeypatch.setattr(SessionApiStreams, "add_child", late_read)
    monkeypatch.setattr(SessionApiPath, "_adopt_child", late_adoption)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran > child.txt")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()

    # Do
    try:
        await _run_turn(vibe_client, session_id, "delegate")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback = CallbackCallParams.model_validate(request.params).callback
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        await vibe_client.request(
            "callback/result",
            _approval(callback.session_id, callback.callback_id, "approve"),
        )
        await _settled(vibe_client, session_id)
    finally:
        await incoming.aclose()

    # Assert
    assert callback.session_id != session_id
    assert (workspace / "child.txt").exists()


@pytest.mark.asyncio
async def test_a_subagent_is_followed_while_its_root_waits_for_it_without_events(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root's model waits for the subagent it just started, so the root
    sends no event while the subagent asks for an approval. Listing the
    subagents fails until then: the app server lists them again on its own.
    """
    # Prepare
    listed = SessionApiStreams.unfollowed_children
    waiting: list[float] = []

    async def failing_list(streams: SessionApiStreams) -> list[str]:
        loop = asyncio.get_running_loop()
        if not waiting or loop.time() < waiting[0] + 0.5:
            raise RuntimeError("list failed")
        return await listed(streams)

    monkeypatch.setattr(SessionApiStreams, "unfollowed_children", failing_list)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran > child.txt")
        messages = json.loads(request.content)["messages"]
        results = sum(item.get("role") == "tool" for item in messages)
        if results == 0:
            return _spawn_call(backend_contract_mistral_response)
        if results == 1:
            waiting.append(asyncio.get_running_loop().time())
            return _tool_call(
                backend_contract_mistral_response, "wait", {"timeout_ms": 30_000}
            )
        return backend_contract_mistral_response("delegated")

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()

    # Do
    try:
        await _start_turn(vibe_client, session_id, "delegate")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback = CallbackCallParams.model_validate(request.params).callback
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        await vibe_client.request(
            "callback/result",
            _approval(callback.session_id, callback.callback_id, "approve"),
        )
        await until_idle(vibe_client, session_id)
        await _settled(vibe_client, session_id)
    finally:
        await incoming.aclose()

    # Assert
    assert callback.session_id != session_id
    assert (workspace / "child.txt").exists()
    assert _texts(await read_session(vibe_client, session_id))[-1] == "delegated"


def _program_call(build: Callable[..., httpx.Response], code: str) -> httpx.Response:
    return _tool_call(build, "run_typescript", {"code": code})


def _spawn_code(name: str) -> str:
    return (
        f'await tools.agents.spawn({{instructions:"You help.",name:"{name}",'
        'message:"child task"});'
    )


@pytest.mark.parametrize(
    ("program", "followed", "lists"),
    [
        pytest.param(
            _spawn_code("h1") + _spawn_code("h2") + 'return "ok";',
            2,
            2,
            id="two spawns",
        ),
        pytest.param(
            _spawn_code("h1")
            + "try {"
            + _spawn_code("h1")
            + '} catch (error) {} return "ok";',
            1,
            1,
            id="a failed spawn",
        ),
    ],
)
@pytest.mark.asyncio
async def test_each_spawn_of_a_program_is_followed_once_and_a_failed_one_lists_nothing(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    program: str,
    followed: int,
    lists: int,
) -> None:
    """Each successful spawn result lists the subagents; a spawn whose result
    is an error (the name is taken) lists nothing.
    """
    # Prepare
    listed, added = SessionApiStreams.unfollowed_children, SessionApiStreams.add_child
    list_calls: list[None] = []
    reads: list[str] = []

    async def counted_list(streams: SessionApiStreams) -> list[str]:
        list_calls.append(None)
        return await listed(streams)

    async def counted_read(
        streams: SessionApiStreams, child_id: str, *args: Any
    ) -> Any:
        read = await added(streams, child_id, *args)
        if read is not None:
            reads.append(child_id)
        return read

    monkeypatch.setattr(SessionApiStreams, "unfollowed_children", counted_list)
    monkeypatch.setattr(SessionApiStreams, "add_child", counted_read)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _program_call(backend_contract_mistral_response, program)

    target_model.mock(side_effect=answer)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    children = (await read_session(vibe_client, session_id)).state.child_sessions

    # Assert
    assert len(children) == followed
    assert sorted(reads) == sorted(child.id for child in children)
    assert len(list_calls) == lists


async def _leave_a_subagent_turn_running(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
    build_gated: Callable[..., httpx.Response],
) -> None:
    """Stop the Session while its subagent runs a Turn and its root is idle."""
    child_started, child_release = asyncio.Event(), asyncio.Event()
    child_calls: list[None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            child_calls.append(None)
            if len(child_calls) == 1:
                return build_gated(
                    "child held", started=child_started, release=child_release
                )
            return build("child carried on")
        if _has_tool_result(request):
            return build("delegated")
        return _spawn_call(build)

    target_model.mock(side_effect=answer)
    try:
        await _run_turn(vibe_client, session_id, "delegate")
        await asyncio.wait_for(child_started.wait(), timeout=10)
        assert (
            await read_session(vibe_client, session_id)
        ).state.session.status.type != "running"
        await stop_session(vibe_client, session_id)
    finally:
        child_release.set()


def _child_calls(model: respx.Route) -> int:
    return sum(1 for call in model.calls if _is_child_call(call.request))


@pytest.mark.asyncio
async def test_a_resume_that_interrupts_the_left_turn_ends_a_subagents_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subagent's Turn a stopped process left, under an idle root, ends as
    interrupted instead of calling the model again.
    """
    # Prepare
    await _leave_a_subagent_turn_running(
        vibe_client,
        session_id,
        target_model,
        backend_contract_mistral_response,
        backend_contract_gated_mistral_response,
    )
    opened = _record_opened_sessions(monkeypatch)
    resume = SessionResumeParams(session_id=session_id, interrupt_left_turn=True)

    # Do
    async with _another_client(process_services) as client:
        await client.request("session/resume", resume)
        await _settled(client, session_id)
        [child] = (await read_session(client, session_id)).state.child_sessions
        [session] = opened
        # The app server does not read a target subagent yet: the runtime does.
        child_read = await session._transport._attachment.request(
            "app_server/session/read",
            target_procedures.SessionReadParams(
                session_id=child.id, turns=PageRequest(limit=1)
            ),
            target_procedures.SessionReadResponse,
        )

    # Assert
    child_turns = child_read.state.turns.items if child_read.state.turns else []
    assert [
        (turn.status, getattr(turn.termination, "reason", None)) for turn in child_turns
    ] == [("terminated", _target_session_store._LEFT_TURN_INTERRUPTED)]
    assert [session.ended_left_turn for session in opened] == [True]


@pytest.mark.asyncio
async def test_a_closed_session_whose_subagent_left_a_turn_running_is_not_moved(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """As a Turn the root left refuses it: the reopen would carry the
    subagent's Turn on in a process no client follows.
    """
    # Prepare
    await _leave_a_subagent_turn_running(
        vibe_client,
        session_id,
        target_model,
        backend_contract_mistral_response,
        backend_contract_gated_mistral_response,
    )
    calls = _child_calls(target_model)

    # Do
    async with _another_client(process_services) as client:
        error = await refused(_relocate(client, session_id, other_folder))
        await asyncio.sleep(0.5)

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert _child_calls(target_model) == calls
    assert _meta(session_folder)["environment"]["working_directory"] == str(workspace)
