"""The model and tool facts a target runtime Session gives the app server."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import dataclasses
import json
from pathlib import Path
from typing import Any, ClassVar

import httpx
from mistralai.vibe.harness.runtime.hosts.local.residency import (
    LocalSessionResidencyPolicy,
)
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    stop_session,
    until_idle,
)
from vibe.app_server import _target_observations, _target_session_store
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._target_observations import (
    ModelAttemptRecord,
    TargetObservation,
    ToolOutcomeRecord,
)
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResult,
    CallbackResultParams,
    ClientCapabilities,
    ServerRequest,
    SessionOptions,
    SessionResumeParams,
    SessionStartParams,
    SessionStartResponse,
    TurnEnqueueParams,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
)

pytestmark = pytest.mark.one_path

_COMMAND = "echo secret-output > note.txt"


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")


class _RecordedSession(TargetRuntimeSession):
    """A target Session that keeps what the runtime queues for it.

    The adapter drains each queue as it reports, so the records are kept here
    as the runtime queues them.
    """

    opened: ClassVar[list[_RecordedSession]] = []
    kept: ClassVar[dict[int, list[TargetObservation]]] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.opened.append(self)

    def recorded(self) -> list[TargetObservation]:
        """What was queued for this Session since the last call."""
        return self.kept.pop(id(self.observations), [])


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[_RecordedSession]:
    """The target Sessions opened from now on, in order."""
    monkeypatch.setattr(_RecordedSession, "opened", [])
    monkeypatch.setattr(_RecordedSession, "kept", {})
    queue_record = _target_observations.TargetObservationQueue.record

    def record(
        queue: _target_observations.TargetObservationQueue,
        observation: TargetObservation,
    ) -> None:
        _RecordedSession.kept.setdefault(id(queue), []).append(observation)
        queue_record(queue, observation)

    monkeypatch.setattr(_target_observations.TargetObservationQueue, "record", record)
    monkeypatch.setattr(_target_session_store, "TargetRuntimeSession", _RecordedSession)
    return _RecordedSession.opened


async def _connect(process_services: ProcessServices) -> AppServerClient:
    return await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )


@pytest_asyncio.fixture
async def vibe_client(
    opened: list[_RecordedSession],
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> AsyncIterator[AppServerClient]:
    client = await _connect(process_services)
    try:
        yield client
    finally:
        await client.close()


async def _start_session(
    client: AppServerClient, workspace: Path, *, auto_approve: bool = True
) -> str:
    workspace.mkdir()
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=auto_approve)
            ),
        )
    )
    return started.state.session.id


@pytest_asyncio.fixture
async def session_id(vibe_client: AppServerClient, tmp_path: Path) -> str:
    return await _start_session(vibe_client, tmp_path / "workspace")


@pytest.fixture
def bash_then_done(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> Callable[[], None]:
    """Script the model to run ``_COMMAND``, then answer ``Done``, for one Turn."""

    def script() -> None:
        target_model.mock(
            side_effect=[
                backend_contract_mistral_response(
                    "",
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps({"command": _COMMAND}),
                            },
                        }
                    ],
                ),
                backend_contract_mistral_response("Done"),
            ]
        )

    return script


async def _run_turn(
    client: AppServerClient, session_id: str, text: str, message_id: str
) -> str:
    started = TurnStartResponse.model_validate(
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text=text)],
                client_user_message_id=message_id,
            ),
        )
    )
    await until_idle(client, session_id)
    return started.turn.id


def _summary(records: list[TargetObservation]) -> list[tuple[Any, ...]]:
    summary: list[tuple[Any, ...]] = []
    for record in records:
        if isinstance(record, ModelAttemptRecord):
            summary.append((
                "model",
                record.turn_id,
                record.call_type,
                record.outcome,
                dict(record.context),
            ))
        elif isinstance(record, ToolOutcomeRecord):
            summary.append((
                "tool",
                record.turn_id,
                record.tool_name,
                record.outcome,
                record.approval,
                dict(record.context),
            ))
        else:
            summary.append(("compaction", record.turn_id, record.succeeded))
    return summary


@pytest.mark.asyncio
async def test_each_model_attempt_and_tool_outcome_is_recorded_without_content(
    vibe_client: AppServerClient,
    session_id: str,
    opened: list[_RecordedSession],
    bash_then_done: Callable[[], None],
) -> None:
    """*Prepare*: A target Session, and a model that runs ``bash``, then answers.
    *Do*: Run a Turn whose message has a client ID.
    *Assert*: The Session's queue holds both model attempts and the tool outcome,
        each with the Session, the Turn and the message the Turn answers, and
        none of the prompt, the command, its output or the answer.
    """
    # Prepare
    bash_then_done()

    # Do
    turn_id = await _run_turn(vibe_client, session_id, "secret-prompt", "message-1")

    # Assert
    records = opened[0].recorded()
    context = {"message_id": "message-1"}
    assert _summary(records) == [
        ("model", turn_id, "main_call", "completed", context),
        ("tool", turn_id, "file_system.bash", "completed", "allowed_once", context),
        ("model", turn_id, "secondary_call", "completed", context),
    ]
    assert {record.session_id for record in records} == {session_id}
    tool = next(record for record in records if isinstance(record, ToolOutcomeRecord))
    assert tool.error_code is None
    assert tool.duration_seconds is not None
    model = next(record for record in records if isinstance(record, ModelAttemptRecord))
    assert model.usage.input_tokens > 0
    assert model.context_messages
    assert model.prompt_characters == len("secret-prompt")
    assert not {"secret-prompt", "secret-output", "Done"} & {
        word for record in records for word in repr(record).replace("'", " ").split()
    }


@pytest.mark.asyncio
async def test_the_message_each_turn_answers_stays_current_in_a_long_session(
    vibe_client: AppServerClient,
    session_id: str,
    opened: list[_RecordedSession],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session whose model answers each Turn at once.
    *Do*: Run two Turns, each with its own message ID.
    *Assert*: Each Turn's model attempt, and the request it sends, carries
        the Session and the Turn's own message ID.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    first = await _run_turn(vibe_client, session_id, "one", "message-1")
    second = await _run_turn(vibe_client, session_id, "two", "message-2")

    # Assert
    assert _summary(opened[0].recorded()) == [
        ("model", first, "main_call", "completed", {"message_id": "message-1"}),
        ("model", second, "main_call", "completed", {"message_id": "message-2"}),
    ]
    sent = [
        json.loads(call.request.content).get("metadata") or {}
        for call in target_model.calls
    ]
    assert [(meta.get("session_id"), meta.get("message_id")) for meta in sent] == [
        (session_id, "message-1"),
        (session_id, "message-2"),
    ]


@pytest.mark.asyncio
async def test_a_queued_prompts_turn_records_the_message_it_answers(
    vibe_client: AppServerClient,
    session_id: str,
    opened: list[_RecordedSession],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session that ran a Turn for one message.
    *Do*: Queue the next prompt, as the CLI sends every prompt.
    *Assert*: The queued prompt's Turn records and sends its own message.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    first = await _run_turn(vibe_client, session_id, "one", "message-1")
    opened[0].recorded()

    # Do
    await vibe_client.request(
        "session/turn/enqueue",
        TurnEnqueueParams.model_validate({
            "sessionId": session_id,
            "idempotencyKey": "message-2",
            "entries": [
                {
                    "role": "user",
                    "entryId": "message-2",
                    "content": [{"type": "text", "text": "two"}],
                }
            ],
        }),
    )
    async with asyncio.timeout(10):
        while True:
            turns = (await read_session(vibe_client, session_id)).state.turns or []
            if (
                turns
                and turns[-1].id != first
                and turns[-1].status.value != "in_progress"
            ):
                break
            await asyncio.sleep(0.02)

    # Assert
    records = opened[0].recorded()
    assert [(record.turn_id != first, dict(record.context)) for record in records] == [
        (True, {"message_id": "message-2"})
    ]
    sent = json.loads(target_model.calls.last.request.content).get("metadata") or {}
    assert sent.get("message_id") == "message-2"


@pytest.mark.asyncio
async def test_a_resumed_session_records_on_its_new_queue(
    vibe_client: AppServerClient,
    session_id: str,
    opened: list[_RecordedSession],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session that ran a Turn, then closed.
    *Do*: Resume it in another app server and run a Turn.
    *Assert*: The resumed Session's queue holds that Turn's model attempt.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "one", "message-1")
    await stop_session(vibe_client, session_id)

    # Do
    client = await _connect(process_services)
    try:
        await client.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
        turn_id = await _run_turn(client, session_id, "two", "message-2")
    finally:
        await client.close()

    # Assert
    resumed = opened[-1]
    assert resumed is not opened[0]
    assert _summary(resumed.recorded()) == [
        ("model", turn_id, "main_call", "completed", {"message_id": "message-2"})
    ]


@pytest.mark.asyncio
async def test_a_session_resumed_while_open_keeps_recording(
    vibe_client: AppServerClient,
    session_id: str,
    opened: list[_RecordedSession],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session that ran a Turn and is still open.
    *Do*: Resume it from the same client, which replaces the open one, and run
        a Turn.
    *Assert*: The replacing Session's queue holds that Turn's model attempt.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "one", "message-1")

    # Do
    await vibe_client.request(
        "session/resume", SessionResumeParams(session_id=session_id)
    )
    turn_id = await _run_turn(vibe_client, session_id, "two", "message-2")

    # Assert
    assert len(opened) == 2
    assert _summary(opened[1].recorded()) == [
        ("model", turn_id, "main_call", "completed", {"message_id": "message-2"})
    ]


@pytest.mark.asyncio
async def test_a_session_resumed_while_open_keeps_its_folder_once_unloaded(
    vibe_client: AppServerClient,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Target Sessions unload once idle for 50 ms; one ran a Turn.
    *Do*: Resume it, still open, from the same client, which shuts the open one
        down; once it unloads, run a Turn.
    *Assert*: The Session rebinds with its folder, and the Turn completes.
    """
    # Prepare
    binds = 0
    bind = _target_session_store.TargetSessionStore._bind

    async def counting_bind(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal binds
        binds += 1
        return await bind(self, *args, **kwargs)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_bind", counting_bind
    )
    manager = _target_session_store.LocalSessionManager

    def short_idle_manager(*args: Any, **kwargs: Any) -> Any:
        policy = kwargs.get("residency_policy") or LocalSessionResidencyPolicy()
        kwargs["residency_policy"] = dataclasses.replace(
            policy, idle_timeout_seconds=0.05
        )
        return manager(*args, **kwargs)

    monkeypatch.setattr(
        _target_session_store, "LocalSessionManager", short_idle_manager
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    session_id = await _start_session(vibe_client, tmp_path / "workspace")
    await _run_turn(vibe_client, session_id, "one", "message-1")

    # Do
    await vibe_client.request(
        "session/resume", SessionResumeParams(session_id=session_id)
    )
    binds_after_resume = binds
    await asyncio.sleep(0.3)  # lets the idle Session unload
    turn_id = await _run_turn(vibe_client, session_id, "two", "message-2")

    # Assert
    assert binds > binds_after_resume  # the Turn rebound the unloaded Session
    turns = (await read_session(vibe_client, session_id)).state.turns or []
    assert (turns[-1].id, turns[-1].status.value) == (turn_id, "completed")


@pytest.mark.asyncio
async def test_an_accepted_steer_is_the_message_the_turn_then_answers(
    vibe_client: AppServerClient,
    opened: list[_RecordedSession],
    target_model: respx.Route,
    bash_then_done: Callable[[], None],
    tmp_path: Path,
) -> None:
    """*Prepare*: A Turn, for one message, waits for the approval of ``bash``.
    *Do*: Steer it with another message, then approve.
    *Assert*: The model call after the steer records and sends the steer's
        message.
    """
    # Prepare
    session_id = await _start_session(
        vibe_client, tmp_path / "workspace", auto_approve=False
    )
    bash_then_done()
    incoming = vibe_client.incoming()
    try:
        started = TurnStartResponse.model_validate(
            await vibe_client.request(
                "turn/start",
                TurnStartParams(
                    session_id=session_id,
                    message=[TextContentBlock(text="write it")],
                    client_user_message_id="message-1",
                ),
            )
        )
        callback_id = await _take_approval(vibe_client, incoming)
    finally:
        await incoming.aclose()

    # Do
    await vibe_client.request(
        "turn/steer",
        TurnSteerParams(
            session_id=session_id,
            expected_turn_id=started.turn.id,
            message=[TextContentBlock(text="also this")],
            client_user_message_id="message-2",
        ),
    )
    await vibe_client.request(
        "callback/result",
        CallbackResultParams(
            session_id=session_id,
            result=CallbackResult(
                callback_id=callback_id,
                output={"type": "approval", "decision": {"type": "approve"}},
            ),
        ),
    )
    await until_idle(vibe_client, session_id)

    # Assert
    models = [
        dict(record.context)
        for record in opened[0].recorded()
        if isinstance(record, ModelAttemptRecord)
    ]
    assert models == [{"message_id": "message-1"}, {"message_id": "message-2"}]
    sent = json.loads(target_model.calls.last.request.content).get("metadata") or {}
    assert sent.get("message_id") == "message-2"


async def _take_approval(
    client: AppServerClient, incoming: AsyncIterator[object]
) -> str:
    """Take the next approval, unanswered; its callback ID."""
    async with asyncio.timeout(10):
        async for message in incoming:
            if isinstance(message, ServerRequest) and message.method == "callback/call":
                callback_id = CallbackCallParams.model_validate(
                    message.params
                ).callback.callback_id
                await client.respond(
                    message.id, CallbackCallResponse(callback_id=callback_id)
                )
                return callback_id
    raise AssertionError("No approval came")


@pytest.mark.asyncio
async def test_a_resume_of_a_busy_session_keeps_the_turns_message(
    vibe_client: AppServerClient,
    opened: list[_RecordedSession],
    target_model: respx.Route,
    bash_then_done: Callable[[], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Turn, for one message, waits for the approval of ``bash``;
        a resume of its still-open Session waits in its saved-history read.
    *Do*: Approve, so the Turn calls the model while the resume waits; then let
        the resume finish.
    *Assert*: That model call records and sends the Turn's message.
    """
    # Prepare
    reading, release = asyncio.Event(), asyncio.Event()
    saved_message_id = _target_session_store.TargetSessionStore._saved_message_id

    async def paused(self: Any, session_id: str) -> str | None:
        reading.set()
        await release.wait()
        return await saved_message_id(self, session_id)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_saved_message_id", paused
    )
    session_id = await _start_session(
        vibe_client, tmp_path / "workspace", auto_approve=False
    )
    bash_then_done()
    incoming = vibe_client.incoming()
    try:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="write it")],
                client_user_message_id="message-1",
            ),
        )
        callback_id = await _take_approval(vibe_client, incoming)
    finally:
        await incoming.aclose()
    resume = asyncio.create_task(
        vibe_client.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
    )
    try:
        async with asyncio.timeout(10):
            await reading.wait()

        # Do
        await vibe_client.request(
            "callback/result",
            CallbackResultParams(
                session_id=session_id,
                result=CallbackResult(
                    callback_id=callback_id,
                    output={"type": "approval", "decision": {"type": "approve"}},
                ),
            ),
        )
        async with asyncio.timeout(10):
            while target_model.call_count < 2:
                await asyncio.sleep(0.01)
        release.set()
        await resume
    finally:
        release.set()
        if not resume.done():
            resume.cancel()
            try:
                await resume
            except asyncio.CancelledError:
                pass
    await until_idle(vibe_client, session_id)

    # Assert
    second = json.loads(target_model.calls[1].request.content).get("metadata") or {}
    assert second.get("message_id") == "message-1"
    models = [
        dict(record.context)
        for session in opened
        for record in session.recorded()
        if isinstance(record, ModelAttemptRecord)
    ]
    assert models == [{"message_id": "message-1"}, {"message_id": "message-1"}]


@pytest.mark.asyncio
async def test_a_failing_recorder_never_changes_the_turn(
    vibe_client: AppServerClient,
    opened: list[_RecordedSession],
    bash_then_done: Callable[[], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Recording and the observation context both raise.
    *Do*: Run a Turn that runs ``bash``.
    *Assert*: The command ran and the Turn completed, with nothing recorded.
    """
    # Prepare
    calls: list[str] = []

    def failing(name: str) -> Callable[..., None]:
        def fail(*_args: object, **_kwargs: object) -> None:
            calls.append(name)
            raise RuntimeError("recorder down")

        return fail

    monkeypatch.setattr(
        _target_observations.TargetObservations, "emit", failing("emit")
    )
    monkeypatch.setattr(
        _target_observations.TargetObservations, "context", failing("context")
    )
    session_id = await _start_session(vibe_client, tmp_path / "workspace")
    bash_then_done()

    # Do
    await _run_turn(vibe_client, session_id, "write it", "message-1")

    # Assert
    turns = (await read_session(vibe_client, session_id)).state.turns or []
    assert turns[-1].status.value == "completed"
    assert (tmp_path / "workspace" / "note.txt").read_text() == "secret-output\n"
    assert calls.count("context") == 2  # once per model call
    assert "emit" in calls
    assert opened[0].recorded() == []
