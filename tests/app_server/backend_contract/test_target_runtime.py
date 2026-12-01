"""A client's commands on a target runtime Session (the opt-in is on)."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext, suppress
import json
from pathlib import Path
import sys
import tomllib
from typing import Any
from unittest.mock import AsyncMock
import uuid

import httpx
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
from vibe.app_server import _target_session_store
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime_host_port import TARGET_RUNTIME_UNSUPPORTED
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    CompletedEffectState,
    FailedEffectState,
    PublicEffectEntry,
    PublicMessageEntry,
    PublicTurnStopReason,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    NOTHING_TO_RETRY_REASON,
    AgentConfig,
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
    ContextInjectParams,
    ModelConfigWriteParams,
    NewWorktreeInput,
    Notification,
    ProtocolErrorCode,
    ProtocolModel,
    ServerRequest,
    SessionArchiveParams,
    SessionCompactParams,
    SessionDeleteParams,
    SessionForkParams,
    SessionHistoryClearParams,
    SessionMoveParams,
    SessionMoveToNoProject,
    SessionOptions,
    SessionPinParams,
    SessionPinResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionRelocateParams,
    SessionResumeParams,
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
    client: AppServerClient, session_id: str, text: str
) -> TurnEnqueueResponse:
    entry_id = str(uuid.uuid4())
    return TurnEnqueueResponse.model_validate(
        await client.request(
            "session/turn/enqueue",
            TurnEnqueueParams.model_validate({
                "sessionId": session_id,
                "idempotencyKey": entry_id,
                "entries": [
                    {
                        "role": "user",
                        "entryId": entry_id,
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
async def test_a_target_session_left_unused_saves_nothing(
    vibe_client: AppServerClient, session_id: str, session_folder: Path
) -> None:
    """It starts in the target runtime only on its first command."""
    # Do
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


async def _sent_caps(
    client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    answer: Callable[..., httpx.Response],
) -> tuple[int | None, int | None]:
    """The ``max_tokens`` of a Turn's request and of a compaction's."""
    target_model.mock(return_value=answer("Done"))
    await _run_turn(client, session_id, "hi")
    await client.request("session/compact", SessionCompactParams(session_id=session_id))
    agent, *_, compaction = (
        json.loads(call.request.content) for call in target_model.calls
    )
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
    queued = await _enqueue(vibe_client, session_id, "read it")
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
        (session_id, queued.queue_item_id, "main_call"),
        (session_id, queued.queue_item_id, "secondary_call"),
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
    *Do*: Queue a prompt, which is refused while the Turn runs, then approve.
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
    await refused(_enqueue(vibe_client, session_id, "while busy"))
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
    store._turn_limits["starting"] = 1
    store._bound_limits["starting"] = 1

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
async def test_a_prompt_queued_while_a_turn_runs_is_refused(
    vibe_client: AppServerClient, session_id: str, waiting_turn: tuple[str, str]
) -> None:
    # Prepare
    turn_id, _ = waiting_turn

    # Do
    error = await refused(_enqueue(vibe_client, session_id, "while busy"))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"reason": TARGET_RUNTIME_UNSUPPORTED, "activeTurnId": turn_id}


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "prompted"),
    [
        pytest.param("note.txt", False, id="a file the rules allow"),
        pytest.param(".env", True, id="a sensitive file"),
    ],
)
async def test_vibes_rules_decide_whether_a_read_asks(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    name: str,
    prompted: bool,
) -> None:
    """The runtime asks about every read; the gate shows only what Vibe asks."""
    # Prepare
    (workspace / name).write_text("hello")
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, "read_file", {"path": name}),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")

    # Assert
    read = await read_session(vibe_client, session_id)
    [effect] = [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicEffectEntry)
    ]
    assert len(prompts) == int(prompted)
    expected = FailedEffectState if prompted else CompletedEffectState
    assert isinstance(effect.state, expected)
    assert read.state.active_callbacks == []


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
            "session/relocate",
            lambda sid: SessionRelocateParams(session_id=sid, cwd="/elsewhere"),
            id="relocate",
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
        return agent.model_copy(update={"builtins": builtins}), provider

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
