"""The product telemetry of target runtime Sessions: the events a local Session sends."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
import json
from pathlib import Path
import tomllib
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    until_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._target_observations import (
    ModelAttemptRecord,
    TargetObservation,
    TargetObservationQueue,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResult,
    CallbackResultParams,
    ClientCapabilities,
    RuntimeReadParams,
    RuntimeReadResponse,
    ServerRequest,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    SessionStopParams,
    TurnStartParams,
)

pytestmark = pytest.mark.one_path

_MODEL = "mistral-vibe-cli-latest"


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")


@pytest.fixture
def telemetry_on(config_dir: Path) -> None:
    """Telemetry on; set before the app server starts, which reads it then."""
    _configure(config_dir, enable_telemetry=True)


@pytest_asyncio.fixture
async def vibe_client(
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    telemetry_on: None,
) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


def _configure(
    config_dir: Path, every_model: dict[str, Any] | None = None, **settings: Any
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    for model in config["models"]:
        model.update(every_model or {})
    config.update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


async def _start(
    client: AppServerClient, workspace: Path, *, auto_approve: bool
) -> str:
    workspace.mkdir(exist_ok=True)
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=auto_approve)
            ),
        )
    )
    return started.state.session.id


async def _run_turn(
    client: AppServerClient,
    session_id: str,
    text: str,
    message_id: str,
    *,
    answer: str | None = None,
) -> None:
    """Run a Turn, answering each approval with ``answer`` when given."""
    incoming = client.incoming()

    async def answering() -> None:
        while True:
            message = await anext(incoming)
            if not (
                isinstance(message, ServerRequest) and message.method == "callback/call"
            ):
                continue
            callback = CallbackCallParams.model_validate(message.params).callback
            await client.respond(
                message.id, CallbackCallResponse(callback_id=callback.callback_id)
            )
            await client.request(
                "callback/result",
                CallbackResultParams(
                    session_id=callback.session_id,
                    result=CallbackResult(
                        callback_id=callback.callback_id,
                        output={"type": "approval", "decision": {"type": answer}},
                    ),
                ),
            )

    task = asyncio.create_task(answering()) if answer is not None else None
    try:
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text=text)],
                client_user_message_id=message_id,
            ),
        )
        await until_idle(client, session_id)
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await incoming.aclose()


async def _settled(client: AppServerClient, session_id: str) -> None:
    waited = await client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )
    assert waited == {"settled": True, "running": []}


async def _model_calls(client: AppServerClient, session_id: str) -> int | None:
    """The model calls the Session's stats count for its own agent."""
    read = RuntimeReadResponse.model_validate(
        await client.request("runtime/read", RuntimeReadParams(session_id=session_id))
    )
    return read.runtime.stats.model_calls


async def _stop(client: AppServerClient, session_id: str) -> None:
    """Close the Session: its close sends what it still holds."""
    await client.request("session/stop", SessionStopParams(session_id=session_id))


def _bash_call(build: Callable[..., httpx.Response], command: str) -> httpx.Response:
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


def _is_child_call(request: httpx.Request) -> bool:
    return any(
        item.get("role") == "user" and "child task" in str(item.get("content"))
        for item in json.loads(request.content)["messages"]
    )


def _has_tool_result(request: httpx.Request) -> bool:
    return any(
        item.get("role") == "tool" for item in json.loads(request.content)["messages"]
    )


def _events(events: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [event["properties"] for event in events if event["event_name"] == name]


def _requests(events: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (
            event["call_type"],
            event["model"],
            event["message_id"],
            event["reasoning_effort"],
        )
        for event in _events(events, "vibe.request_sent")
    ]


def _tools(events: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (
            event["tool_name"],
            event["status"],
            event["decision"],
            event["approval_type"],
            event["approval_source"],
            event["approval_reason"],
        )
        for event in _events(events, "vibe.tool_call_finished")
    ]


@pytest.mark.asyncio
async def test_each_model_call_is_one_request_sent_with_its_call_type(
    vibe_client: AppServerClient,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    telemetry_events: list[dict[str, Any]],
) -> None:
    """*Prepare*: An auto-approved target Session whose model runs ``bash``,
        then answers.
    *Do*: Run a Turn for one message, then close the Session.
    *Assert*: Each model call is one ``vibe.request_sent``, the first a
        ``main_call`` and the next a ``secondary_call``, with the Turn's
        message, and counts in the Session's stats, as on a local Session;
        ``bash`` reports the bypass that ran it.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo hi > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    session_id = await _start(vibe_client, tmp_path / "workspace", auto_approve=True)

    # Do
    await _run_turn(vibe_client, session_id, "write it", "message-1")
    model_calls = await _model_calls(vibe_client, session_id)
    await _stop(vibe_client, session_id)

    # Assert
    assert model_calls == 2
    assert _requests(telemetry_events) == [
        ("main_call", _MODEL, "message-1", "off"),
        ("secondary_call", _MODEL, "message-1", "off"),
    ]
    request = _events(telemetry_events, "vibe.request_sent")[0]
    assert request["nb_context_messages"] == 2
    assert request["nb_prompt_chars"] == len("write it")
    assert request["nb_context_chars"] > 0
    assert _tools(telemetry_events) == [
        ("bash", "success", "execute", "always", "bypass", "bypass")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("approve", ("success", "execute", "ask", "user", "plain_ask")),
        ("deny", ("failure", "skip", "ask", "user", "plain_ask")),
    ],
)
async def test_a_call_the_user_answers_reports_the_answer(
    vibe_client: AppServerClient,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    telemetry_events: list[dict[str, Any]],
    answer: str,
    expected: tuple[Any, ...],
) -> None:
    """*Prepare*: A target Session that asks before ``bash``.
    *Do*: Run a Turn whose model runs ``bash``, and answer the approval.
    *Assert*: ``vibe.tool_call_finished`` and ``vibe.tool_approval.resolved``
        report the user's answer, and the plain prompt that asked for it, as on
        a local Session.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo hi > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    session_id = await _start(vibe_client, tmp_path / "workspace", auto_approve=False)

    # Do
    await _run_turn(vibe_client, session_id, "write it", "message-1", answer=answer)

    # Assert
    assert _tools(telemetry_events) == [("bash", *expected)]
    assert [
        (event["tool_name"], event["decision"], event["prompt_source"])
        for event in _events(telemetry_events, "vibe.tool_approval.resolved")
    ] == [("bash", answer, "plain_ask")]


@pytest.mark.asyncio
async def test_a_call_a_session_grant_runs_reports_the_grant_it_matched(
    vibe_client: AppServerClient,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    telemetry_events: list[dict[str, Any]],
) -> None:
    """*Prepare*: A target Session where the user approved ``bash`` for the
        Session.
    *Do*: Run another Turn whose model runs the same command.
    *Assert*: That call ran without asking, and reports the config allow
        and the session grant it matched, with the grant's kind, as a local
        Session reports them.
    """
    # Prepare
    command = "echo hi > note.txt"
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Done"),
            _bash_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Done again"),
        ]
    )
    session_id = await _start(vibe_client, tmp_path / "workspace", auto_approve=False)
    await _run_turn(
        vibe_client, session_id, "write it", "message-1", answer="approve_for_session"
    )

    # Do
    await _run_turn(vibe_client, session_id, "again", "message-2")

    # Assert
    assert _tools(telemetry_events) == [
        ("bash", "success", "execute", "ask", "user", "plain_ask"),
        ("bash", "success", "execute", "always", "config", "session_grant_matched"),
    ]
    assert [
        event["grant_scope_kind"]
        for event in _events(telemetry_events, "vibe.tool_call_finished")
    ] == [None, "exact_command"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("echo hi", ("success", "execute", "always", "config", "allowlist")),
        ("vim note.txt", ("failure", "skip", "never", "never", "policy_deny")),
    ],
)
async def test_a_call_the_rules_settle_reports_the_rule(
    vibe_client: AppServerClient,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    telemetry_events: list[dict[str, Any]],
    command: str,
    expected: tuple[Any, ...],
) -> None:
    """*Prepare*: A target Session that asks before ``bash``, whose default
        rules allow ``echo`` and deny ``vim``.
    *Do*: Run a Turn whose model runs ``command``, answering no approval.
    *Assert*: The call ran or was refused without asking, and
        ``vibe.tool_call_finished`` reports the allowlist or the policy deny,
        as a local Session's gate does.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Done"),
        ]
    )
    session_id = await _start(vibe_client, tmp_path / "workspace", auto_approve=False)

    # Do
    await _run_turn(vibe_client, session_id, "run it", "message-1")

    # Assert
    assert _tools(telemetry_events) == [("bash", *expected)]


@pytest.mark.asyncio
async def test_a_subagents_model_calls_and_tools_are_reported_as_a_local_ones(
    vibe_client: AppServerClient,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    telemetry_events: list[dict[str, Any]],
) -> None:
    """*Prepare*: An auto-approved target Session whose model spawns a
        subagent that runs ``bash``.
    *Do*: Run a Turn for one message and wait for the subagent.
    *Assert*: The subagent's model calls are ``vibe.request_sent`` of the
        root, with the root's message, not counted in the root's stats, and
        its ``bash`` is a
        ``vibe.tool_call_finished`` of the subagent with its model and the
        bypass that ran it, as on a local Session.
    """

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran > c.txt")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": "return await tools.agents.spawn("
                '{instructions:"You help.",name:"helper",message:"child task"});'
            },
        )

    target_model.mock(side_effect=answer)
    session_id = await _start(vibe_client, tmp_path / "workspace", auto_approve=True)

    # Do
    await _run_turn(vibe_client, session_id, "delegate", "message-1")
    await _settled(vibe_client, session_id)
    model_calls = await _model_calls(vibe_client, session_id)
    await _stop(vibe_client, session_id)

    # Assert
    assert model_calls == 2  # the root's own: not its subagent's
    assert sorted(_requests(telemetry_events)) == sorted([
        ("main_call", _MODEL, "message-1", "off"),
        ("secondary_call", _MODEL, "message-1", "off"),
        ("main_call", _MODEL, "message-1", "off"),
        ("secondary_call", _MODEL, "message-1", "off"),
    ])
    child_tools = [
        event
        for event in _events(telemetry_events, "vibe.tool_call_finished")
        if event.get("parent_session_id") == session_id
    ]
    assert [
        (
            event["tool_name"],
            event["status"],
            event["model"],
            event["decision"],
            event["approval_type"],
            event["approval_source"],
        )
        for event in child_tools
    ] == [("bash", "success", _MODEL, "execute", "always", "bypass")]
    assert child_tools[0]["session_id"] != session_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("summary", "failed"),
    [("<summary>first</summary>", None), (None, "tool_call")],
    ids=["compacted", "failed"],
)
async def test_an_automatic_compaction_reports_its_threshold_and_failure_reason(
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    telemetry_events: list[dict[str, Any]],
    summary: str | None,
    failed: str | None,
) -> None:
    """*Prepare*: A target Session whose first answer fills its context past
        the compaction threshold, and whose summary is ``summary``, or a tool
        call that a summary may not be.
    *Do*: Run a second Turn, which compacts first.
    *Assert*: ``vibe.auto_compact_triggered`` reports the compaction, and a
        failed one also ``vibe.compaction_failed`` with its reason, as on a
        local Session.
    """
    # Prepare
    _configure(config_dir, {"auto_compact_threshold": 60_000}, enable_telemetry=True)
    answered = 0

    def answer(_request: httpx.Request) -> httpx.Response:
        nonlocal answered
        answered += 1
        if answered == 1:
            return backend_contract_mistral_response("first", completion_tokens=65_000)
        if summary is None:
            # Every summary, retries included, is a tool call.
            return _bash_call(backend_contract_mistral_response, "echo no")
        return backend_contract_mistral_response(summary if answered == 2 else "second")

    target_model.mock(side_effect=answer)
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session_id = await _start(client, tmp_path / "workspace", auto_approve=True)
        await _run_turn(client, session_id, "one", "message-1")

        # Do
        await _run_turn(client, session_id, "two", "message-2")
        await _stop(client, session_id)
    finally:
        await client.close()

    # Assert
    triggered = _events(telemetry_events, "vibe.auto_compact_triggered")
    assert [
        (event["status"], event["auto_compact_threshold"]) for event in triggered
    ] == [("failure" if failed else "success", 60_000)]
    assert [
        event["reason"] for event in _events(telemetry_events, "vibe.compaction_failed")
    ] == ([failed] if failed else [])


@pytest.mark.asyncio
async def test_a_retried_attempt_of_a_model_call_is_not_reported_again(
    vibe_client: AppServerClient,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    telemetry_events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An auto-approved target Session whose runtime reports each
        model attempt twice under its action, as it reports a stalled stream
        and its retry.
    *Do*: Run a Turn for one message, then close the Session.
    *Assert*: The call is one ``vibe.request_sent`` and one model call, as a
        local Session retries a stall inside the call it reported once.
    """
    # Prepare
    record = TargetObservationQueue.record

    def retried(queue: TargetObservationQueue, observation: TargetObservation) -> None:
        record(queue, observation)
        if isinstance(observation, ModelAttemptRecord):
            record(queue, observation)

    monkeypatch.setattr(TargetObservationQueue, "record", retried)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    session_id = await _start(vibe_client, tmp_path / "workspace", auto_approve=True)

    # Do
    await _run_turn(vibe_client, session_id, "hello", "message-1")
    model_calls = await _model_calls(vibe_client, session_id)
    await _stop(vibe_client, session_id)

    # Assert
    assert model_calls == 1
    assert _requests(telemetry_events) == [("main_call", _MODEL, "message-1", "off")]


@pytest.mark.asyncio
async def test_model_calls_left_in_the_queue_are_reported_when_the_session_closes(
    vibe_client: AppServerClient,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    telemetry_events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An auto-approved target Session whose model answers, with
        the runtime's records held back from its queue until the Turn ended.
    *Do*: Queue the held records, then close the Session.
    *Assert*: No update reported the model call; the close does, once.
    """
    # Prepare
    held: list[tuple[TargetObservationQueue, TargetObservation]] = []
    record = TargetObservationQueue.record

    def hold(queue: TargetObservationQueue, observation: TargetObservation) -> None:
        held.append((queue, observation))

    monkeypatch.setattr(TargetObservationQueue, "record", hold)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    session_id = await _start(vibe_client, tmp_path / "workspace", auto_approve=True)
    await _run_turn(vibe_client, session_id, "hello", "message-1")
    monkeypatch.setattr(TargetObservationQueue, "record", record)
    reported_before_close = _requests(telemetry_events)

    # Do
    for queue, observation in held:
        queue.record(observation)
    await _stop(vibe_client, session_id)

    # Assert
    assert held
    assert reported_before_close == []
    assert _requests(telemetry_events) == [("main_call", _MODEL, "message-1", "off")]
