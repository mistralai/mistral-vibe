"""A malformed request is the client's error; a value the server stored or read
that does not validate is the server's.

The first answers ``invalid_params`` with the request's own issues. The second
answers ``internal_error`` and is reported: an ``invalid_params`` would tell
the client it sent something wrong, and keep the bug out of crash reports.
Each method is sent a request with a parameter it does not have, so a method
whose parameters a later change stops checking as request parameters shows
here by name.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
import logging
from pathlib import Path
import re
from typing import Any, cast

import httpx
from pydantic import BaseModel, ValidationError
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import connect_backend_contract_client
from vibe.app_server import (
    _unified_harness_backend_adapter as adapter_module,
    server as server_module,
)
from vibe.app_server._dispatch import UnreadableDataError
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_api_session import ApiSessionState
from vibe.app_server.client import AppServerClient
from vibe.app_server.events import CallbackRequested
from vibe.app_server.models import PublicCallbackEntry, PublicSessionState
from vibe.app_server.protocol import (
    SERVER_METHODS,
    AgentConfig,
    AppServerResponseError,
    CallbackResult,
    CallbackResultError,
    CallbackResultParams,
    ClientCapabilities,
    InvalidParamsData,
    ProtocolError,
    ProtocolErrorCode,
    SessionOptions,
    SessionReadParams,
    SessionStartParams,
    SessionStartResponse,
)
from vibe.app_server.session import AppServerSession

pytestmark = pytest.mark.one_path

_UNKNOWN_PARAMETER = "notAParameter"
_NO_SESSION = "00000000-0000-0000-0000-000000000000"

_ANSWERS_WITHOUT_READING_PARAMETERS: dict[str, ProtocolErrorCode | None] = {
    # Subscriptions and readiness reads take what they know and ignore the rest.
    "artifacts/subscribe": None,
    "session/lease/subscribe": None,
    "session/ready/read": None,
    "session/ready/wait": None,
    # Advertised for clients that declare what serves them, not this one.
    "agents/list": ProtocolErrorCode.METHOD_NOT_FOUND,
    "session/title/update": ProtocolErrorCode.METHOD_NOT_FOUND,
    "shell/interrupt": ProtocolErrorCode.METHOD_NOT_FOUND,
    "shell/run": ProtocolErrorCode.METHOD_NOT_FOUND,
}
"""Methods whose answer to an unknown parameter is not ``invalid_params``, with
that answer (None: they succeed)."""


@pytest_asyncio.fixture
async def client(
    backend_contract_mistral_api: Any, process_services: ProcessServices
) -> AsyncIterator[AppServerClient]:
    connected = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval", "user_input"]),
        process_services=process_services,
    )
    try:
        yield connected
    finally:
        await connected.close()


async def _start(client: AppServerClient, cwd: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start", SessionStartParams(agent_config=AgentConfig(cwd=str(cwd)))
        )
    )
    return started.state.session.id


async def _refusal(
    client: AppServerClient, method: str, session_id: str
) -> ProtocolError | None:
    try:
        await asyncio.wait_for(
            client.request(method, {"sessionId": session_id, _UNKNOWN_PARAMETER: True}),
            5,
        )
    except AppServerResponseError as exc:
        return exc.error
    return None


async def _answer(
    client: AppServerClient, method: str, session_id: str
) -> ProtocolErrorCode | None:
    refusal = await _refusal(client, method, session_id)
    return None if refusal is None else refusal.code


@pytest.mark.parametrize("method", SERVER_METHODS)
@pytest.mark.asyncio
async def test_a_request_with_a_parameter_its_method_lacks_is_invalid_params(
    method: str, client: AppServerClient, tmp_path: Path
) -> None:
    """*Prepare*: A client with a Session open.
    *Do*: Call ``method`` with a parameter it does not have.
    *Assert*: The answer is ``invalid_params`` naming that parameter, as a
        check of the request's parameters gives it, or the known answer of a
        method that does not read its parameters.
    """
    # Prepare
    session_id = await _start(client, tmp_path)

    # Do
    refusal = await _refusal(client, method, session_id)

    # Assert
    expected = _ANSWERS_WITHOUT_READING_PARAMETERS.get(
        method, ProtocolErrorCode.INVALID_PARAMS
    )
    assert (None if refusal is None else refusal.code) == expected
    if expected is ProtocolErrorCode.INVALID_PARAMS:
        assert refusal is not None
        issues = InvalidParamsData.model_validate(refusal.data).issues
        assert [_UNKNOWN_PARAMETER] in [issue.path for issue in issues]


@pytest.mark.parametrize("method", SERVER_METHODS)
@pytest.mark.asyncio
async def test_a_malformed_request_without_a_session_is_never_an_internal_error(
    method: str, client: AppServerClient
) -> None:
    """*Prepare*: A client with no Session open.
    *Do*: Call ``method`` with a parameter it does not have.
    *Assert*: The method refuses it as the client's error, or asks for a
        Session first; it never answers as if the server had failed.
    """
    # Do
    answer = await _answer(client, method, _NO_SESSION)

    # Assert
    assert answer in {
        ProtocolErrorCode.INVALID_PARAMS,
        ProtocolErrorCode.CONFLICT,
        _ANSWERS_WITHOUT_READING_PARAMETERS.get(method),
    }


@pytest.mark.asyncio
async def test_data_the_server_read_that_fails_validation_is_an_internal_error(
    client: AppServerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A Session whose stored state no longer validates when read.
    *Do*: Read it.
    *Assert*: The client gets ``internal_error`` naming the exception type,
        not ``invalid_params`` with the stored value's fields as parameters.
        The failure is reported and logged by where it failed, without the
        stored value.
    """
    # Prepare
    session_id = await _start(client, tmp_path)
    reported: list[BaseException] = []
    monkeypatch.setattr(
        server_module, "capture_sentry_exception", lambda exc, **_: reported.append(exc)
    )
    monkeypatch.setattr(
        server_module.AppServer, "_crash_reporting_client", lambda self: object()
    )

    def unreadable(self: ApiSessionState, *args: object, **kwargs: object) -> None:
        PublicSessionState.model_validate({"history": "not a list"})

    monkeypatch.setattr(ApiSessionState, "reset", unreadable)

    # Do
    with pytest.raises(AppServerResponseError) as raised:
        await client.request("session/read", SessionReadParams(session_id=session_id))

    # Assert
    assert raised.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert raised.value.error.data == {"exceptionType": "ValidationError"}
    assert_stored_values_are_not_reported(reported, caplog, "history")


def test_request_parameters_are_checked_as_request_parameters() -> None:
    """*Prepare*: The app server's modules.
    *Do*: Find each place that validates a request's parameters.
    *Assert*: Each uses ``validate_params``, which answers a failure as the
        client's ``invalid_params``: no other validation takes them.
    """
    # Prepare
    package = Path(server_module.__file__).parent
    checks = re.compile(
        r"(validate_wire|model_validate|validate_python)\(\s*[\w\.]*,?\s*"
        r"raw_params\b"
    )

    # Do
    unchecked = [
        f"{path.relative_to(package)}:{source[: match.start()].count(chr(10)) + 1}"
        for path in sorted(package.rglob("*.py"))
        for source in [path.read_text(encoding="utf-8")]
        for match in checks.finditer(source)
    ]

    # Assert
    assert unchecked == []


@pytest.fixture
def backend_contract_capabilities() -> ClientCapabilities:
    return ClientCapabilities(callback_kinds=["user_input"])


@pytest.fixture
def backend_contract_session_options() -> SessionOptions:
    return SessionOptions(enabled_tools=["ask_user_question"])


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_an_answer_that_is_not_an_answer_is_invalid_params(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A Session whose model asks the user a question.
    *Do*: Answer it with an output that is not a question's answer.
    *Assert*: The client is told its answer is invalid, as a parameter it
        sent, not as a failure of the server.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "question-1",
                        "index": 0,
                        "function": {
                            "name": "ask_user_question",
                            "arguments": json.dumps({
                                "questions": [
                                    {
                                        "question": "Ship it?",
                                        "options": [{"label": "Yes"}, {"label": "No"}],
                                    }
                                ]
                            }),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    refusals: list[ProtocolErrorCode] = []

    # Do
    async for event in backend_contract_session.act("ask me"):
        if not isinstance(event, CallbackRequested):
            continue
        client = await backend_contract_session._ensure_attached()
        params = CallbackResultParams(
            session_id=backend_contract_session.session_id,
            result=CallbackResult(
                callback_id=event.callback.callback_id,
                output={"type": "user_input", "result": {"answers": "not a list"}},
            ),
        )
        try:
            await client.request("callback/result", params)
        except AppServerResponseError as exc:
            refusals.append(exc.error.code)
        await backend_contract_session.interrupt()

    # Assert
    assert refusals == [ProtocolErrorCode.INVALID_PARAMS]


def _user_turn(session_id: str, **fields: object) -> dict[str, object]:
    return {
        "sessionId": session_id,
        "idempotencyKey": "turn-1",
        "entries": [
            {
                "role": "user",
                "entryId": "turn-1",
                "content": [{"type": "text", "text": "hello"}],
            }
        ],
        **fields,
    }


@pytest.mark.both_paths
@pytest.mark.parametrize(
    "fields",
    [
        {"delivery": "queue"},
        {"hops": 2},
        {"reply": True},
        {"awaitingAnswer": True},
        {"report": True},
    ],
)
@pytest.mark.asyncio
async def test_a_user_turn_with_a_message_only_field_is_invalid_params(
    fields: dict[str, object], backend_contract_session: AppServerSession
) -> None:
    """*Prepare*: A Session.
    *Do*: Enqueue a user turn carrying a field only a message from another
        Session may carry.
    *Assert*: The client is told its request is invalid.
    """
    # Prepare
    client = await backend_contract_session._ensure_attached()

    # Do
    with pytest.raises(AppServerResponseError) as raised:
        await client.request(
            "session/turn/enqueue",
            _user_turn(backend_contract_session.session_id, **fields),
        )

    # Assert
    assert raised.value.error.code is ProtocolErrorCode.INVALID_PARAMS


class _RefusingEnqueueParams(BaseModel):
    never_sent: int


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_turn_the_server_cannot_hand_to_its_session_is_an_internal_error(
    backend_contract_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
    session_api_path: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A Session whose server-side form of a turn refuses every
        turn, as when the server's and its Session's models drift apart.
    *Do*: Enqueue a valid user turn.
    *Assert*: The client gets ``internal_error`` and the failure is
        reported without the value that failed, not ``invalid_params`` for
        a request it sent right.
    """
    if session_api_path:
        pytest.skip("this path queues the turn in its own prompt queue")
    # Prepare
    client = await backend_contract_session._ensure_attached()
    reported: list[BaseException] = []
    monkeypatch.setattr(
        server_module, "capture_sentry_exception", lambda exc, **_: reported.append(exc)
    )
    monkeypatch.setattr(
        server_module.AppServer, "_crash_reporting_client", lambda self: object()
    )
    monkeypatch.setattr(
        adapter_module, "HarnessTurnEnqueueParams", _RefusingEnqueueParams
    )

    # Do
    with pytest.raises(AppServerResponseError) as raised:
        await client.request(
            "session/turn/enqueue", _user_turn(backend_contract_session.session_id)
        )

    # Assert
    assert raised.value.error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert_stored_values_are_not_reported(reported, caplog, "never_sent")


def assert_stored_values_are_not_reported(
    reported: list[BaseException], caplog: pytest.LogCaptureFixture, failed_field: str
) -> None:
    assert len(reported) == 1
    error = reported[0]
    assert isinstance(error, UnreadableDataError)
    assert f"{failed_field}: " in str(error)
    assert error.__cause__ is None and error.__context__ is None
    assert error.__traceback__ is not None
    formatter = logging.Formatter()
    logged = [
        formatter.format(record) for record in caplog.records if record.levelno >= 30
    ]
    assert sum(str(error) in text for text in logged) == 1
    assert not any("not a list" in text for text in logged)


@pytest.mark.parametrize("key", ["my key is sk-1", "33612345678", "with space", ""])
def test_the_key_of_a_stored_mapping_is_not_reported(key: str) -> None:
    """*Prepare*: A stored value that fails under a key of its own content.
    *Do*: Build what the server reports for it.
    *Assert*: The report names the field and the failure, not the key.
    """

    class Stored(BaseModel):
        entries: dict[str, int]

    with pytest.raises(ValidationError) as raised:
        Stored.model_validate({"entries": {key: "not a number"}})
    error = UnreadableDataError.from_validation_error(raised.value)
    assert str(error) == "ValidationError: entries.<key>: int_parsing"


def test_the_index_of_a_stored_list_is_reported() -> None:
    """*Prepare*: A stored list whose second item fails.
    *Do*: Build what the server reports for it.
    *Assert*: The report names the list and the item's index.
    """

    class Stored(BaseModel):
        items: list[int]

    with pytest.raises(ValidationError) as raised:
        Stored.model_validate({"items": [1, "not a number"]})
    error = UnreadableDataError.from_validation_error(raised.value)
    assert str(error) == "ValidationError: items.1: int_parsing"


class _Callbacks:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def read_open_callbacks(self) -> list[PublicCallbackEntry]:
        raise self._error

    async def reject_callback_delivery(
        self, session_id: str, callback_id: str, error: CallbackResultError
    ) -> None:
        return None


async def _read_callbacks_that_fail_with(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> tuple[list[PublicCallbackEntry] | None, list[BaseException]]:
    reported: list[BaseException] = []
    monkeypatch.setattr(
        server_module, "capture_sentry_exception", lambda exc, **_: reported.append(exc)
    )
    monkeypatch.setattr(
        server_module.AppServer, "_crash_reporting_client", lambda self: object()
    )
    server = object.__new__(server_module.AppServer)
    read = await server._read_callbacks_of(
        cast(Any, _Callbacks(error)), "session/resume"
    )
    return read, reported


@pytest.mark.asyncio
async def test_an_unreadable_open_callback_is_logged_without_its_content(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: A Session whose stored open callbacks fail their model.
    *Do*: Read them while attaching.
    *Assert*: The failure is reported and logged by where the value failed,
        without the value.
    """
    stored = {"history": "not a list"}
    with pytest.raises(ValidationError) as refused:
        PublicSessionState.model_validate(stored)
    caplog.clear()

    read, reported = await _read_callbacks_that_fail_with(monkeypatch, refused.value)

    assert read is None
    assert_stored_values_are_not_reported(reported, caplog, "history")


@pytest.mark.asyncio
async def test_an_open_callback_read_failure_keeps_its_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: A Session whose open callbacks cannot be read at all.
    *Do*: Read them while attaching.
    *Assert*: The log keeps the failure's traceback, which holds no value.
    """
    caplog.clear()

    read, reported = await _read_callbacks_that_fail_with(
        monkeypatch, RuntimeError("transport closed")
    )

    assert read is None
    assert [type(exc) for exc in reported] == [RuntimeError]
    assert any(
        record.exc_info is not None and "transport closed" in record.getMessage()
        for record in caplog.records
    )
