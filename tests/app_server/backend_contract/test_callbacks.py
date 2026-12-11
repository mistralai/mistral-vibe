from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
import json
import os
from typing import Any, BinaryIO, cast

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_client,
    connect_backend_contract_host,
    read_session,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.events import (
    AppServerEvent,
    CallbackRequested,
    HistoryEntryAdded,
    HistoryEntryUpdated,
    SessionSnapshot,
    TurnStarted,
)
from vibe.app_server.models import (
    AnsweredCallbackState,
    CancelledCallbackState,
    CompletedEffectState,
    PublicCallbackEntry,
    PublicEffectEntry,
    PublicMessageEntry,
    PublicTurnStatus,
    TextContentBlock,
    UserAnswer,
    UserInputCallbackOutput,
    UserQuestionResult,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResult,
    CallbackResultParams,
    ClientCapabilities,
    ClientInfo,
    Notification,
    ProtocolError,
    ProtocolErrorCode,
    ServerRequest,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionStopParams,
    TurnCompletedParams,
    TurnInterruptParams,
    TurnStartParams,
)
from vibe.app_server.server import AppServer
from vibe.app_server.session import AppServerSession, AppServerTurnError
from vibe.app_server.transport import (
    JsonRpcTransport,
    StdioJsonRpcTransport,
    memory_transport_pair,
)

pytestmark = pytest.mark.both_paths


@pytest.fixture
def backend_contract_session_options() -> SessionOptions:
    return SessionOptions(enabled_tools=["ask_user_question"])


@pytest.fixture
def backend_contract_capabilities() -> ClientCapabilities:
    return ClientCapabilities(callback_kinds=["user_input"])


def _user_question_response(
    build_response: Callable[..., httpx.Response],
) -> httpx.Response:
    return build_response(
        "",
        tool_calls=[
            {
                "id": "question-1",
                "index": 0,
                "function": {
                    "name": "ask_user_question",
                    "arguments": (
                        '{"questions":[{"question":"Ship it?",'
                        '"options":[{"label":"Yes"},{"label":"No"}]}]}'
                    ),
                },
            }
        ],
    )


def _user_answer(answer: str) -> UserInputCallbackOutput:
    return UserInputCallbackOutput(
        result=UserQuestionResult(
            answers=[UserAnswer(question="Ship it?", answer=answer)]
        )
    )


@pytest.mark.asyncio
async def test_user_input_callback_round_trips_through_the_backend(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    callback_id: str | None = None
    events = []

    async for event in backend_contract_session.act("ask me"):
        if isinstance(event, CallbackRequested):
            callback_id = event.callback.callback_id
            await backend_contract_session.respond_to_callback(
                callback_id, _user_answer("Yes")
            )
        events.append(event)

    assert callback_id is not None
    assert any(isinstance(event, HistoryEntryUpdated) for event in events)
    assert [
        event.entry.id
        for event in events
        if isinstance(event, HistoryEntryAdded)
        and isinstance(event.entry, PublicCallbackEntry)
    ] == [callback_id]
    effect = next(
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicEffectEntry)
    )
    assert isinstance(effect.state, CompletedEffectState)
    assert backend_contract_session.state.active_callbacks == []
    # The model reads the answer as the question's tool result.
    body = json.loads(backend_contract_mistral_api.calls[-1].request.content)
    [tool_message] = [m for m in body["messages"] if m["role"] == "tool"]
    assert json.loads(tool_message["content"]) == _user_answer("Yes").result.model_dump(
        mode="json", by_alias=True
    )
    # Every reader of the Session applies the answer's batch.
    assert "could not apply a batch" not in caplog.text


@pytest.mark.asyncio
async def test_an_open_question_stays_reported_after_a_message_is_steered_in(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A Turn whose model asked a question and waits for the answer.
    *Do*: Steer a message into the Turn, as a subagent's reply is, then read.
    *Assert*: The read still reports the question as open and the Session as
        blocked on it, and answering it still reaches the model.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    callback_id: str | None = None
    read_after_steer = None

    # Do
    async for event in backend_contract_session.act("ask me"):
        if isinstance(event, CallbackRequested):
            callback_id = event.callback.callback_id
            await backend_contract_session.inject_user_context(
                "A message that arrives while the question is open",
                require_active_turn=True,
            )
            read_after_steer = await read_session(
                backend_contract_connection.client, backend_contract_session.session_id
            )
            await backend_contract_session.respond_to_callback(
                callback_id, _user_answer("Yes")
            )

    # Assert
    assert callback_id is not None and read_after_steer is not None
    state = read_after_steer.state
    assert [callback.callback_id for callback in state.active_callbacks] == [
        callback_id
    ]
    assert state.session.status.type == "blocked"
    [question] = state.active_callbacks
    history = state.history or []
    [steer] = [
        entry
        for entry in history
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and entry.source == "turn_steer"
    ]
    [turn] = [turn for turn in state.turns or [] if turn.id == steer.turn_id]
    [question_entry] = [
        entry
        for entry in history
        if isinstance(entry, PublicCallbackEntry) and entry.callback_id == callback_id
    ]
    assert steer.turn_id == question.turn_id
    assert question.input_entry_id == turn.input_entry_id != steer.id
    assert question_entry.generation_status == "in_progress"
    body = json.loads(backend_contract_mistral_api.calls[-1].request.content)
    [tool_message] = [m for m in body["messages"] if m["role"] == "tool"]
    assert json.loads(tool_message["content"]) == _user_answer("Yes").result.model_dump(
        mode="json", by_alias=True
    )


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_ask_user_question_rejects_unknown_llm_arguments(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "question-bad-args",
                        "index": 0,
                        "function": {
                            "name": "ask_user_question",
                            "arguments": (
                                '{"questions":[{"question":"Ship it?",'
                                '"description":"CI is green","multiple":true,'
                                '"options":[{"label":"Yes"},{"label":"No"}]}]}'
                            ),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("Fixed"),
        ]
    )
    callbacks: list[CallbackRequested] = []

    async for event in backend_contract_session.act("ask me"):
        if isinstance(event, CallbackRequested):
            callbacks.append(event)

    assert callbacks == []
    body = json.loads(backend_contract_mistral_api.calls[-1].request.content)
    [tool_message] = [m for m in body["messages"] if m["role"] == "tool"]
    assert "additional" in tool_message["content"].lower() or (
        "description" in tool_message["content"]
    )


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_an_answer_the_runtime_did_not_take_leaves_the_question_open(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session API path whose first answer to a question does not
        reach the runtime.
    *Do*: Answer "No", which fails, then answer "Yes".
    *Assert*: The second answer is taken, not refused as a conflict, and the
        question settles with it.
    """
    # Prepare
    from vibe.app_server._session_api_commands import SessionApiCommands

    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    answer_question = SessionApiCommands.answer_question
    sent = 0

    async def failing_once(
        self: SessionApiCommands, params: CallbackResultParams, callback_id: str
    ) -> Any:
        nonlocal sent
        sent += 1
        if sent == 1:
            raise RuntimeError("The runtime did not answer")
        return await answer_question(self, params, callback_id)

    monkeypatch.setattr(SessionApiCommands, "answer_question", failing_once)
    callback_id: str | None = None

    # Do
    async for event in backend_contract_session.act("ask me"):
        if isinstance(event, CallbackRequested):
            callback_id = event.callback.callback_id
            with pytest.raises(AppServerResponseError):
                await backend_contract_session.respond_to_callback(
                    callback_id, _user_answer("No")
                )
            await backend_contract_session.respond_to_callback(
                callback_id, _user_answer("Yes")
            )

    # Assert
    question = next(
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicCallbackEntry) and entry.callback_id == callback_id
    )
    assert question.state == AnsweredCallbackState(output=_user_answer("Yes"))


@pytest.mark.asyncio
async def test_answered_user_input_callback_survives_a_new_host(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(enabled_tools=["ask_user_question"]),
        capabilities=ClientCapabilities(callback_kinds=["user_input"]),
        process_services=process_services,
    )
    callback_id: str | None = None
    try:
        session = await connection.host.open_session()
        try:
            async for event in session.act("ask me"):
                if isinstance(event, CallbackRequested):
                    callback_id = event.callback.callback_id
                    await session.respond_to_callback(callback_id, _user_answer("Yes"))
            session_id = session.session_id
        finally:
            await session.close()
    finally:
        await connection.host.close()

    callbacks = await _resumed_callbacks(session_id, process_services)

    assert callback_id is not None
    assert [callback.callback_id for callback in callbacks] == [callback_id]
    assert callbacks[0].state == AnsweredCallbackState(output=_user_answer("Yes"))
    assert callbacks[0].generation_status == "completed"


@pytest.mark.asyncio
async def test_interrupted_user_input_callback_survives_a_new_host(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=_user_question_response(backend_contract_mistral_response)
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(enabled_tools=["ask_user_question"]),
        capabilities=ClientCapabilities(callback_kinds=["user_input"]),
        process_services=process_services,
    )
    callback_id: str | None = None
    try:
        session = await connection.host.open_session()
        try:
            async for event in session.act("ask me"):
                if isinstance(event, CallbackRequested):
                    callback_id = event.callback.callback_id
                    await session.interrupt()
            session_id = session.session_id
        finally:
            await session.close()
    finally:
        await connection.host.close()

    callbacks = await _resumed_callbacks(session_id, process_services)

    assert callback_id is not None
    assert [callback.callback_id for callback in callbacks] == [callback_id]
    assert isinstance(callbacks[0].state, CancelledCallbackState)


@pytest.mark.asyncio
async def test_approval_policy_switches_during_a_callback_and_remains_selected(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )

    async for event in backend_contract_session.act("ask me"):
        if not isinstance(event, CallbackRequested):
            continue
        assert (
            await backend_contract_session.resources.agents.switch_policy(
                "auto-approve"
            )
        ).name == "auto-approve"
        assert (
            await backend_contract_session.resources.agents.switch_policy("ask")
        ).name == "ask"
        assert (
            await backend_contract_session.resources.agents.switch_policy(
                "auto-approve"
            )
        ).name == "auto-approve"
        await backend_contract_session.respond_to_callback(
            event.callback.callback_id, _user_answer("Yes")
        )

    assert (
        backend_contract_session.resources.agents.active_policy.name == "auto-approve"
    )


@pytest.mark.asyncio
async def test_callback_response_is_idempotent_and_rejects_a_conflict(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )

    async for event in backend_contract_session.act("ask me"):
        if not isinstance(event, CallbackRequested):
            continue
        await backend_contract_session.respond_to_callback(
            event.callback.callback_id, _user_answer("Yes")
        )
        await backend_contract_session.respond_to_callback(
            event.callback.callback_id, _user_answer("Yes")
        )
        with pytest.raises(AppServerResponseError) as exc_info:
            await backend_contract_session.respond_to_callback(
                event.callback.callback_id, _user_answer("No")
            )
        assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_callback_answer_for_an_unknown_session_is_not_found(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )

    async for event in backend_contract_session.act("ask me"):
        if not isinstance(event, CallbackRequested):
            continue
        backend_contract_session._callback_sessions[event.callback.callback_id] = (
            "unknown-session"
        )
        with pytest.raises(AppServerResponseError) as exc_info:
            await backend_contract_session.respond_to_callback(
                event.callback.callback_id, _user_answer("Yes")
            )
        assert exc_info.value.error.code is ProtocolErrorCode.NOT_FOUND
        del backend_contract_session._callback_sessions[event.callback.callback_id]
        await backend_contract_session.respond_to_callback(
            event.callback.callback_id, _user_answer("Yes")
        )


@pytest.mark.asyncio
async def test_interrupt_closes_an_open_callback(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=_user_question_response(backend_contract_mistral_response)
    )
    callback_id: str | None = None

    async for event in backend_contract_session.act("ask me"):
        if isinstance(event, CallbackRequested):
            callback_id = event.callback.callback_id
            await backend_contract_session.interrupt()

    assert callback_id is not None
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_session.respond_to_callback(
            callback_id, _user_answer("Yes")
        )

    callback = next(
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicCallbackEntry) and entry.callback_id == callback_id
    )
    assert exc_info.value.error.code is ProtocolErrorCode.CALLBACK_CLOSED
    assert isinstance(callback.state, CancelledCallbackState)
    assert callback.generation_status == "completed"
    assert backend_contract_session.state.active_callbacks == []
    turns = backend_contract_session.state.turns or []
    assert turns[-1].status is PublicTurnStatus.INTERRUPTED


@pytest.mark.asyncio
async def test_reconnect_redelivers_an_open_callback_before_accepting_its_result(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    stream = backend_contract_session.act("ask me")

    try:
        first_callback = await _next_event(stream, CallbackRequested)
        disconnected_client = backend_contract_session._connection.current
        assert disconnected_client is not None
        await disconnected_client.close()

        snapshot = await _next_event(stream, SessionSnapshot)
        redelivered = await _next_event(stream, CallbackRequested)
        assert snapshot.state.session.id == backend_contract_session.session_id
        assert redelivered.callback.callback_id == first_callback.callback.callback_id
        assert backend_contract_session._connection.current is not disconnected_client

        await backend_contract_session.respond_to_callback(
            redelivered.callback.callback_id, _user_answer("Yes")
        )
        _ = [event async for event in stream]
    finally:
        await stream.aclose()

    effect = next(
        entry
        for entry in backend_contract_session.history
        if isinstance(entry, PublicEffectEntry)
    )
    assert isinstance(effect.state, CompletedEffectState)
    assert backend_contract_session.state.active_callbacks == []


@pytest.mark.asyncio
async def test_a_failed_read_of_open_callbacks_after_reconnect_keeps_the_client(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    stream = backend_contract_session.act("ask me")

    try:
        first_callback = await _next_event(stream, CallbackRequested)
        reads = 0

        async def failing_read(
            self: UnifiedHarnessBackendAdapter,
        ) -> list[PublicCallbackEntry]:
            # An attach reads twice: to check the client's capabilities, then
            # to send the callbacks again. Both fail.
            nonlocal reads
            reads += 1
            raise RuntimeError("The runtime did not answer")

        monkeypatch.setattr(
            UnifiedHarnessBackendAdapter, "read_open_callbacks", failing_read
        )
        disconnected_client = backend_contract_session._connection.current
        assert disconnected_client is not None
        await disconnected_client.close()
        await _next_event(stream, SessionSnapshot)
        reconnected_client = backend_contract_session._connection.current

        await backend_contract_session.respond_to_callback(
            first_callback.callback.callback_id, _user_answer("Yes")
        )
        _ = [event async for event in stream]
    finally:
        await stream.aclose()

    assert reads == 2
    assert reconnected_client is not disconnected_client
    assert backend_contract_session._connection.current is reconnected_client
    assert backend_contract_session.state.active_callbacks == []


@pytest.mark.asyncio
async def test_reconnect_refuses_a_client_that_cannot_answer_an_open_callback(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    stream = backend_contract_session.act("ask me")

    try:
        await _next_event(stream, CallbackRequested)
        connection = backend_contract_session._connection
        connection._capabilities = ClientCapabilities(callback_kinds=[])
        disconnected_client = connection.current
        assert disconnected_client is not None
        await disconnected_client.close()

        with pytest.raises(AppServerResponseError) as exc_info:
            await _next_event(stream, SessionSnapshot)
    finally:
        await stream.aclose()

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert exc_info.value.error.data == {"missingCallbackKinds": ["user_input"]}


@pytest.mark.asyncio
async def test_reconnect_without_its_capability_check_rejects_a_callback_it_cannot_answer(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
    session_api_path: bool,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    stream = backend_contract_session.act("ask me")

    try:
        await _next_event(stream, CallbackRequested)
        reads = 0
        read = UnifiedHarnessBackendAdapter.read_open_callbacks

        async def check_read_fails(
            self: UnifiedHarnessBackendAdapter,
        ) -> list[PublicCallbackEntry]:
            # The capability check reads first and fails; the re-send's read works.
            nonlocal reads
            reads += 1
            if reads == 1:
                raise RuntimeError("The runtime did not answer")
            return await read(self)

        monkeypatch.setattr(
            UnifiedHarnessBackendAdapter, "read_open_callbacks", check_read_fails
        )
        connection = backend_contract_session._connection
        connection._capabilities = ClientCapabilities(callback_kinds=[])
        disconnected_client = connection.current
        assert disconnected_client is not None
        await disconnected_client.close()
        await _next_event(stream, SessionSnapshot)
        async with asyncio.timeout(5):
            while reads < 2:
                await asyncio.sleep(0.01)
        reconnected_client = connection.current

        after_reconnect: list[AppServerEvent] = []

        async def read_the_turn_out() -> None:
            async for event in stream:
                after_reconnect.append(event)

        # The rejection ends the question without an answer from the client.
        # The direct path fails the Turn; on the Session API path the question's
        # call fails, and the model goes on.
        if session_api_path:
            await read_the_turn_out()
            failure = None
        else:
            with pytest.raises(AppServerTurnError) as failed:
                await read_the_turn_out()
            failure = str(failed.value)
    finally:
        await stream.aclose()

    rejection = "The client does not support user_input callbacks"
    assert not any(isinstance(event, CallbackRequested) for event in after_reconnect)
    if session_api_path:
        [question] = [
            entry
            for entry in backend_contract_session.history
            if isinstance(entry, PublicCallbackEntry)
        ]
        assert question.state == CancelledCallbackState(reason=rejection)
    else:
        assert failure == rejection
    assert reconnected_client is not disconnected_client
    assert connection.current is reconnected_client
    assert backend_contract_session.state.active_callbacks == []


@pytest.mark.asyncio
async def test_reconnect_does_not_send_again_a_callback_delivered_live_during_its_read(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    stream = backend_contract_session.act("ask me")

    try:
        first_callback = await _next_event(stream, CallbackRequested)
        callback_id = first_callback.callback.callback_id
        reads = 0
        read = AppServer._read_open_callbacks

        async def live_delivery_during_read(
            server: AppServer, attach_method: str
        ) -> list[PublicCallbackEntry] | None:
            # The re-send's read is a request on the Session API path: the
            # event stream can deliver the callback live while it is in flight.
            nonlocal reads
            reads += 1
            callbacks = await read(server, attach_method)
            if reads == 2:
                for callback in callbacks or []:
                    await server._deliver_callback(callback)
            return callbacks

        monkeypatch.setattr(
            AppServer, "_read_open_callbacks", live_delivery_during_read
        )
        disconnected_client = backend_contract_session._connection.current
        assert disconnected_client is not None
        await disconnected_client.close()
        await _next_event(stream, SessionSnapshot)
        redelivered = await _next_event(stream, CallbackRequested)

        await backend_contract_session.respond_to_callback(
            redelivered.callback.callback_id, _user_answer("Yes")
        )
        later = [
            event
            async for event in stream
            if isinstance(event, CallbackRequested)
            and event.callback.callback_id == callback_id
        ]
    finally:
        await stream.aclose()

    assert reads == 2
    assert redelivered.callback.callback_id == callback_id
    assert later == []


@pytest.mark.asyncio
async def test_a_callback_sent_again_on_reconnect_is_not_sent_live_after_it(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    stream = backend_contract_session.act("ask me")

    try:
        first_callback = await _next_event(stream, CallbackRequested)
        callback_id = first_callback.callback.callback_id
        redeliver = AppServer._redeliver_open_callbacks

        async def live_delivery_after_redelivery(
            server: AppServer, attach_method: str
        ) -> None:
            # A subagent the stream adopts after the re-send publishes its
            # open callbacks live: the same ones the re-send just sent.
            await redeliver(server, attach_method)
            for callback in await server._read_open_callbacks(attach_method) or []:
                await server._publish_callback(callback)

        monkeypatch.setattr(
            AppServer, "_redeliver_open_callbacks", live_delivery_after_redelivery
        )
        disconnected_client = backend_contract_session._connection.current
        assert disconnected_client is not None
        await disconnected_client.close()
        await _next_event(stream, SessionSnapshot)
        redelivered = await _next_event(stream, CallbackRequested)

        await backend_contract_session.respond_to_callback(
            redelivered.callback.callback_id, _user_answer("Yes")
        )
        later = [
            event
            async for event in stream
            if isinstance(event, CallbackRequested)
            and event.callback.callback_id == callback_id
        ]
    finally:
        await stream.aclose()

    assert redelivered.callback.callback_id == callback_id
    assert later == []


@pytest.mark.asyncio
async def test_reconnect_announces_the_running_turn_before_its_open_callback(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    stream = backend_contract_session.act("ask me")

    try:
        started = await _next_event(stream, TurnStarted)
        await _next_event(stream, CallbackRequested)
        disconnected_client = backend_contract_session._connection.current
        assert disconnected_client is not None
        await disconnected_client.close()

        await _next_event(stream, SessionSnapshot)
        announced = await _next_event_of(stream, (TurnStarted, CallbackRequested))
        redelivered = await _next_event(stream, CallbackRequested)

        await backend_contract_session.respond_to_callback(
            redelivered.callback.callback_id, _user_answer("Yes")
        )
        _ = [event async for event in stream]
    finally:
        await stream.aclose()

    assert isinstance(announced, TurnStarted)
    assert announced.turn.id == started.turn.id
    assert announced.turn.status is PublicTurnStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_rejected_callback_delivery_closes_the_callback(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_api_path: bool,
) -> None:
    """*Prepare*: A client that refuses the question its Turn asks.
    *Do*: Run the Turn.
    *Assert*: The question closes. The direct path fails the Turn; on the
        Session API path the question's call fails and the Turn completes.
    """
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    client = await connect_backend_contract_client(
        session_options=SessionOptions(enabled_tools=["ask_user_question"]),
        capabilities=ClientCapabilities(callback_kinds=["user_input"]),
        process_services=process_services,
    )
    incoming = client.incoming()
    try:
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=started.state.session.id,
                message=[TextContentBlock(text="ask me")],
            ),
        )

        callback_id: str | None = None
        completed: TurnCompletedParams | None = None
        while completed is None:
            message = await asyncio.wait_for(anext(incoming), timeout=5)
            if isinstance(message, ServerRequest) and message.method == "callback/call":
                callback = CallbackCallParams.model_validate(message.params).callback
                callback_id = callback.callback_id
                await client.respond(
                    message.id,
                    CallbackCallResponse(
                        callback_id=callback.callback_id, accepted=False
                    ),
                )
                continue
            if isinstance(message, Notification) and message.method == "turn/completed":
                completed = TurnCompletedParams.model_validate(message.params)

        state = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=started.state.session.id)
            )
        ).state
    finally:
        await incoming.aclose()
        await client.close()

    assert callback_id is not None
    if session_api_path:
        assert completed.turn.status is PublicTurnStatus.COMPLETED
    else:
        assert completed.turn.status is PublicTurnStatus.FAILED
        assert completed.turn.error is not None
    assert state.active_callbacks == []


async def _start_question_turn(
    capabilities: ClientCapabilities, process_services: ProcessServices
) -> tuple[AppServerClient, str]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(enabled_tools=["ask_user_question"]),
        capabilities=capabilities,
        process_services=process_services,
    )
    try:
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="ask me")]
            ),
        )
    except BaseException:
        await client.close()
        raise
    return client, session_id


async def _turn_completed(
    incoming: AsyncGenerator[Notification | ServerRequest],
    on_callback: Callable[[ServerRequest, PublicCallbackEntry], Any] | None = None,
) -> TurnCompletedParams:
    while True:
        message = await asyncio.wait_for(anext(incoming), timeout=5)
        if isinstance(message, ServerRequest) and message.method == "callback/call":
            assert on_callback is not None, "the client was sent a callback"
            await on_callback(
                message, CallbackCallParams.model_validate(message.params).callback
            )
            continue
        if isinstance(message, Notification) and message.method == "turn/completed":
            return TurnCompletedParams.model_validate(message.params)


async def _next_turn_completes(
    client: AppServerClient,
    incoming: AsyncGenerator[Notification | ServerRequest],
    session_id: str,
) -> TurnCompletedParams:
    await client.request(
        "turn/start",
        TurnStartParams(
            session_id=session_id, message=[TextContentBlock(text="go on")]
        ),
    )
    return await _turn_completed(incoming)


@pytest.mark.asyncio
async def test_a_client_that_cannot_show_a_question_keeps_its_connection(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_api_path: bool,
) -> None:
    """*Prepare*: A client without the `user_input` callback kind.
    *Do*: The model asks it a question, then the client starts another Turn.
    *Assert*: The client gets no `callback/call` and keeps its connection; the
        question is rejected as a refused delivery is (the model goes on on the
        Session API path, the Turn fails on the direct path), and the next
        Turn completes.
    """
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
            backend_contract_mistral_response("Again"),
        ]
    )
    client, session_id = await _start_question_turn(
        ClientCapabilities(callback_kinds=[]), process_services
    )
    incoming = client.incoming()
    try:
        completed = await _turn_completed(incoming)
        next_turn = await _next_turn_completes(client, incoming, session_id)
    finally:
        await incoming.aclose()
        await client.close()

    if session_api_path:
        assert completed.turn.status is PublicTurnStatus.COMPLETED
    else:
        assert completed.turn.status is PublicTurnStatus.FAILED
        assert completed.turn.error is not None
        assert (
            completed.turn.error.message
            == "The client does not support user_input callbacks"
        )
    assert next_turn.turn.status is PublicTurnStatus.COMPLETED


@pytest.mark.parametrize(
    "acknowledgement",
    [{"accepted": "maybe"}, {"callbackId": "another-callback", "accepted": True}],
    ids=["malformed", "another_callback"],
)
@pytest.mark.asyncio
async def test_a_malformed_acknowledgement_refuses_the_question_not_the_connection(
    acknowledgement: dict[str, Any],
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_api_path: bool,
) -> None:
    """*Prepare*: A client that acknowledges `callback/call` with a malformed
        result, or one for another callback.
    *Do*: The model asks it a question, then the client starts another Turn.
    *Assert*: The question is rejected as a refused delivery is, the client
        keeps its connection, and the next Turn completes.
    """
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
            backend_contract_mistral_response("Again"),
        ]
    )
    client, session_id = await _start_question_turn(
        ClientCapabilities(callback_kinds=["user_input"]), process_services
    )
    incoming = client.incoming()

    async def acknowledge_badly(
        message: ServerRequest, callback: PublicCallbackEntry
    ) -> None:
        await client.respond(message.id, acknowledgement)

    try:
        completed = await _turn_completed(incoming, acknowledge_badly)
        next_turn = await _next_turn_completes(client, incoming, session_id)
    finally:
        await incoming.aclose()
        await client.close()

    if session_api_path:
        assert completed.turn.status is PublicTurnStatus.COMPLETED
    else:
        assert completed.turn.status is PublicTurnStatus.FAILED
        assert completed.turn.error is not None
        assert completed.turn.error.message == "Client did not accept callback delivery"
    assert next_turn.turn.status is PublicTurnStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_malformed_acknowledgement_after_the_answer_keeps_the_answer(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A client that answers a question, then acknowledges its
        `callback/call` with a malformed result.
    *Do*: Run the Turn.
    *Assert*: The Turn completes and the model reads the answer.
    """
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    client, session_id = await _start_question_turn(
        ClientCapabilities(callback_kinds=["user_input"]), process_services
    )
    incoming = client.incoming()

    async def answer_then_acknowledge_badly(
        message: ServerRequest, callback: PublicCallbackEntry
    ) -> None:
        await client.request(
            "callback/result", _answer_params(session_id, callback.callback_id)
        )
        await client.respond(message.id, {"accepted": "maybe"})

    try:
        completed = await _turn_completed(incoming, answer_then_acknowledge_badly)
    finally:
        await incoming.aclose()
        await client.close()

    assert completed.turn.status is PublicTurnStatus.COMPLETED
    _assert_the_model_read_yes(backend_contract_mistral_api)


@pytest.mark.parametrize(
    "refusal",
    [
        {"result": {"accepted": "maybe"}},
        {"result": {"callbackId": "", "accepted": False}},
        {"error": {"code": "internal_error", "message": "Cannot show it"}},
    ],
    ids=["malformed", "not_accepted", "error"],
)
@pytest.mark.asyncio
async def test_a_refusal_after_the_question_closed_keeps_the_connection(
    refusal: dict[str, Any],
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Turn waiting on a question, interrupted before the client
        acknowledges its `callback/call`.
    *Do*: Refuse the delivery once the Turn has ended, then start another Turn.
    *Assert*: The client keeps its connection and the next Turn completes.
    """
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Again"),
        ]
    )
    client, session_id = await _start_question_turn(
        ClientCapabilities(callback_kinds=["user_input"]), process_services
    )
    incoming = client.incoming()
    try:
        while True:
            message = await asyncio.wait_for(anext(incoming), timeout=5)
            if isinstance(message, ServerRequest) and message.method == "callback/call":
                asked = message
                break
        callback = CallbackCallParams.model_validate(asked.params).callback
        assert callback.turn_id is not None
        await client.request(
            "turn/interrupt",
            TurnInterruptParams(
                session_id=session_id, expected_turn_id=callback.turn_id
            ),
        )
        interrupted = await _turn_completed(incoming)
        if "result" in refusal and "callbackId" in refusal["result"]:
            refusal["result"]["callbackId"] = callback.callback_id
        await client.respond(
            asked.id,
            refusal.get("result"),
            error=ProtocolError.model_validate(refusal["error"])
            if "error" in refusal
            else None,
        )
        next_turn = await _next_turn_completes(client, incoming, session_id)
    finally:
        await incoming.aclose()
        await client.close()

    assert interrupted.turn.status is PublicTurnStatus.INTERRUPTED
    assert next_turn.turn.status is PublicTurnStatus.COMPLETED


@pytest.mark.parametrize(
    "output",
    [
        {"type": "user_input", "result": {"answers": "Yes"}},
        {"type": "user_input", "result": {"answers": [], "canceled": True}},
        {"type": "approval", "decision": {"type": "approve"}},
        "Yes",
        None,
    ],
    ids=["malformed", "unknown_field", "another_kind", "not_an_object", "missing"],
)
@pytest.mark.asyncio
async def test_a_malformed_answer_is_refused_and_the_question_stays_open(
    output: Any,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Turn waiting on a question to the user.
    *Do*: Answer it with an output that is not a `user_input` answer, then
        with a valid one.
    *Assert*: The bad answer gets an `invalid_params` error and the client
        keeps its connection; the question stays open, the valid answer
        completes the Turn, and the model reads it.
    """
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    client, session_id = await _start_question_turn(
        ClientCapabilities(callback_kinds=["user_input"]), process_services
    )
    incoming = client.incoming()
    refusals: list[AppServerResponseError] = []

    async def answer_badly_then_well(
        message: ServerRequest, callback: PublicCallbackEntry
    ) -> None:
        await client.respond(
            message.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        refusals.append(
            await _answer_badly_then_well(
                client, session_id, callback.callback_id, output
            )
        )

    try:
        completed = await _turn_completed(incoming, answer_badly_then_well)
    finally:
        await incoming.aclose()
        await client.close()

    [refusal] = refusals
    assert refusal.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert completed.turn.status is PublicTurnStatus.COMPLETED
    _assert_the_model_read_yes(backend_contract_mistral_api)


@pytest.mark.asyncio
async def test_a_malformed_answer_to_a_question_asked_again_after_resume_is_refused(
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session stopped while its Turn waits on a question, then
        resumed from a new app server, which asks the question again.
    *Do*: Answer it with an output that is not a `user_input` answer, then
        with a valid one.
    *Assert*: The bad answer gets an `invalid_params` error and the client
        keeps its connection; the valid answer completes the Turn.
    """
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    client, session_id = await _start_question_turn(
        ClientCapabilities(callback_kinds=["user_input"]), process_services
    )
    incoming = client.incoming()
    try:
        await _next_callback_call(incoming)
        await client.request("session/stop", SessionStopParams(session_id=session_id))
    finally:
        await incoming.aclose()
        await client.close()
    resumed = await _connect_over(
        "memory", ClientCapabilities(callback_kinds=["user_input"]), process_services
    )
    incoming = resumed.incoming()
    refusals: list[AppServerResponseError] = []

    async def answer_badly_then_well(
        message: ServerRequest, callback: PublicCallbackEntry
    ) -> None:
        await resumed.respond(
            message.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        refusals.append(
            await _answer_badly_then_well(
                resumed, session_id, callback.callback_id, "Yes"
            )
        )

    try:
        await resumed.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
        completed = await _turn_completed(incoming, answer_badly_then_well)
    finally:
        await incoming.aclose()
        await resumed.close()

    [refusal] = refusals
    assert refusal.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert completed.turn.status is PublicTurnStatus.COMPLETED
    _assert_the_model_read_yes(backend_contract_mistral_api)


def _answer_params(session_id: str, callback_id: str) -> CallbackResultParams:
    return CallbackResultParams(
        session_id=session_id,
        result=CallbackResult(
            callback_id=callback_id,
            output=_user_answer("Yes").model_dump(mode="json", by_alias=True),
        ),
    )


async def _answer_badly_then_well(
    client: AppServerClient, session_id: str, callback_id: str, output: Any
) -> AppServerResponseError:
    with pytest.raises(AppServerResponseError) as refused:
        await client.request(
            "callback/result",
            {
                "sessionId": session_id,
                "result": {"callbackId": callback_id, "output": output},
            },
        )
    await client.request("callback/result", _answer_params(session_id, callback_id))
    return refused.value


def _assert_the_model_read_yes(mistral_api: respx.Route) -> None:
    body = json.loads(mistral_api.calls[-1].request.content)
    [tool_message] = [m for m in body["messages"] if m["role"] == "tool"]
    assert json.loads(tool_message["content"]) == _user_answer("Yes").result.model_dump(
        mode="json", by_alias=True
    )


@pytest.mark.parametrize("transport", ["memory", "stdio"])
@pytest.mark.asyncio
async def test_a_question_open_at_session_stop_is_asked_again_after_resume(
    transport: str,
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session stopped with `session/stop` while its turn waits on
        a question to the user.
    *Do*: Resume it from a new app server, then answer the question it sends.
    *Assert*: After the resume response, the client gets `turn/started` for the
        same turn, then `callback/call` with the same callback ID; the answer
        completes the turn. The stdio case runs over OS pipes, as Desktop does.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _user_question_response(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    capabilities = ClientCapabilities(callback_kinds=["user_input"])
    first = await _connect_over(transport, capabilities, process_services)
    incoming = first.incoming()
    try:
        started = SessionStartResponse.model_validate(
            await first.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        await first.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="ask me")]
            ),
        )
        asked = await _next_callback_call(incoming)
        await first.request("session/stop", SessionStopParams(session_id=session_id))
    finally:
        await incoming.aclose()
        await first.close()
    second = await _connect_over(transport, capabilities, process_services)
    incoming = second.incoming()

    # Do
    try:
        resumed = SessionResumeResponse.model_validate(
            await second.request(
                "session/resume", SessionResumeParams(session_id=session_id)
            )
        )
        before_the_question: list[str] = []
        turn_announced: str | None = None
        reasked: CallbackCallParams | None = None
        while reasked is None:
            message = await asyncio.wait_for(anext(incoming), timeout=5)
            if isinstance(message, ServerRequest) and message.method == "callback/call":
                reasked = CallbackCallParams.model_validate(message.params)
                await second.respond(
                    message.id,
                    CallbackCallResponse(
                        callback_id=reasked.callback.callback_id, accepted=True
                    ),
                )
            elif isinstance(message, Notification):
                before_the_question.append(message.method)
                if message.method == "turn/started":
                    turn_announced = cast(dict[str, dict[str, str]], message.params)[
                        "turn"
                    ]["id"]
        await second.request(
            "callback/result",
            CallbackResultParams(
                session_id=session_id,
                result=CallbackResult(
                    callback_id=reasked.callback.callback_id,
                    output=_user_answer("Yes").model_dump(mode="json", by_alias=True),
                ),
            ),
        )
        completed: TurnCompletedParams | None = None
        while completed is None:
            message = await asyncio.wait_for(anext(incoming), timeout=5)
            if isinstance(message, Notification) and message.method == "turn/completed":
                completed = TurnCompletedParams.model_validate(message.params)
    finally:
        await incoming.aclose()
        await second.close()

    # Assert
    assert resumed.state.session.status.type in {"running", "blocked"}
    assert "turn/started" in before_the_question
    assert turn_announced == asked.callback.turn_id
    assert reasked.callback.callback_id == asked.callback.callback_id
    assert reasked.callback.turn_id == asked.callback.turn_id
    assert reasked.callback.detail.kind == "user_input"
    assert completed.turn.id == asked.callback.turn_id
    assert completed.turn.status is PublicTurnStatus.COMPLETED


async def _connect_over(
    transport: str, capabilities: ClientCapabilities, process_services: ProcessServices
) -> AppServerClient:
    client_transport, server_transport = (
        memory_transport_pair() if transport == "memory" else _stdio_transport_pair()
    )
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    await client.start()
    await client.initialize(
        ClientInfo(name="backend-contract-test", version="0"), capabilities
    )
    await client.notify("initialized")
    return client


def _stdio_transport_pair() -> tuple[JsonRpcTransport, JsonRpcTransport]:
    """Two newline-delimited JSON-RPC ends over OS pipes."""
    to_server_read, to_server_write = os.pipe()
    to_client_read, to_client_write = os.pipe()
    client = _PipeTransport(
        os.fdopen(to_client_read, "rb"), os.fdopen(to_server_write, "wb")
    )
    server = _PipeTransport(
        os.fdopen(to_server_read, "rb"), os.fdopen(to_client_write, "wb")
    )
    return client, server


class _PipeTransport(StdioJsonRpcTransport):
    """A stdio end that closes its pipe on close, so the peer reads EOF."""

    def __init__(self, reader: BinaryIO, writer: BinaryIO) -> None:
        super().__init__(reader, writer)
        self._pipe = writer

    async def close(self) -> None:
        await super().close()
        self._pipe.close()


async def _next_callback_call(incoming: AsyncGenerator[object]) -> CallbackCallParams:
    while True:
        message = await asyncio.wait_for(anext(incoming), timeout=5)
        if isinstance(message, ServerRequest) and message.method == "callback/call":
            return CallbackCallParams.model_validate(message.params)


async def _resumed_callbacks(
    session_id: str, process_services: ProcessServices
) -> list[PublicCallbackEntry]:
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["user_input"]),
        process_services=process_services,
    )
    try:
        resumed = await connection.host.resume_session(session_id)
        try:
            return [
                entry
                for entry in resumed.history
                if isinstance(entry, PublicCallbackEntry)
            ]
        finally:
            await resumed.close()
    finally:
        await connection.host.close()


async def _next_event[EventT](
    stream: AsyncGenerator[AppServerEvent], event_type: type[EventT]
) -> EventT:
    async for event in stream:
        if isinstance(event, event_type):
            return event
    raise AssertionError(f"Event stream ended before {event_type.__name__}")


async def _next_event_of(
    stream: AsyncGenerator[AppServerEvent], event_types: tuple[type, ...]
) -> AppServerEvent:
    async for event in stream:
        if isinstance(event, event_types):
            return event
    raise AssertionError("Event stream ended before the expected event")
