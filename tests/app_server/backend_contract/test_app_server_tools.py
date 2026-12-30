"""The tools the app server runs: the same results on both paths.

The direct path registers them on the local runtime's Host; the Session API path
declares them in ``AgentHarnessState.tools`` and answers their ``client_tool``
callbacks. Each test runs on both and checks the same values, so the model, the
history and the client see the same thing whichever path runs.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
import json
from pathlib import Path
from typing import Any

from git import Repo
import httpx
from pydantic import JsonValue
import pytest
import respx

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server._client_provided_tools import (
    ClientToolCall,
    ClientToolDefinition,
    ClientToolResult,
    ClientTools,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server._tool_bridge import INTERRUPTED
from vibe.app_server.models import (
    CompletedEffectState,
    FailedEffectState,
    PublicEffectEntry,
)
from vibe.app_server.protocol import ClientCapabilities, SessionOptions
from vibe.app_server.session import AppServerSession
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools.builtins.todo import Todo, TodoArgs

pytestmark = pytest.mark.both_paths


@pytest.fixture
def backend_contract_session_options() -> SessionOptions:
    return SessionOptions(enabled_tools=["todo"])


def _tool_call(
    build_response: Callable[..., httpx.Response], name: str, arguments: object
) -> httpx.Response:
    return build_response(
        "",
        tool_calls=[
            {
                "id": "call-1",
                "index": 0,
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    )


def _tool_messages(api: respx.Route) -> list[Any]:
    """What the model read back for each tool call, in its last request."""
    body = json.loads(api.calls[-1].request.content)
    return [message for message in body["messages"] if message["role"] == "tool"]


def _effects(session: AppServerSession) -> list[PublicEffectEntry]:
    return [entry for entry in session.history if isinstance(entry, PublicEffectEntry)]


@pytest.mark.asyncio
async def test_a_vibe_tool_reads_and_records_the_same_on_both_paths(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A session whose model writes its todo list.
    *Do*: Run the Turn.
    *Assert*: The model reads the todo tool's JSON result, and the history
    records the same completed call, approval included, on both paths.
    """
    # Prepare
    todos = {
        "action": "write",
        "todos": [{"id": "1", "content": "Ship it", "status": "pending"}],
    }
    backend_contract_mistral_api.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, "todo", todos),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    _ = [event async for event in backend_contract_session.act("plan it")]

    # Assert
    [message] = _tool_messages(backend_contract_mistral_api)
    # The exact text, key order included: the model reads it.
    assert message["content"] == json.dumps({
        "verb": "Updated",
        "todos": [
            {"id": "1", "content": "Ship it", "status": "pending", "priority": "medium"}
        ],
        "total_count": 1,
        "message": "Updated 1 todos",
    })
    [effect] = _effects(backend_contract_session)
    assert effect.tool_call_id == "call-1"
    assert isinstance(effect.state, CompletedEffectState)
    assert effect.state.model_dump(exclude={"duration_ms"}) == {
        "status": "completed",
        "output": {
            "todos": [
                {
                    "id": "1",
                    "content": "Ship it",
                    "status": "pending",
                    "priority": "medium",
                }
            ]
        },
        "outputText": message["content"],
        "display": {
            "success": True,
            "verb": "Updated",
            "message": "1 todos",
            "warnings": [],
            "approvalNote": None,
            "suffix": "",
        },
        "decision": "execute",
        "approvalType": "always",
        "approvalSource": "config",
    }


class _Runner:
    def __init__(self, annotations: dict[str, JsonValue] | None = None) -> None:
        self.calls: list[ClientToolCall] = []
        self._annotations = {"trace": "t1"} if annotations is None else annotations

    async def call_tool(self, call: ClientToolCall) -> ClientToolResult:
        self.calls.append(call)
        return ClientToolResult(output={"echo": "hi"}, annotations=self._annotations)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "annotations", [{"trace": "t1"}, {}], ids=["annotated", "not-annotated"]
)
async def test_a_client_tool_runs_and_reads_the_same_on_both_paths(
    annotations: dict[str, JsonValue],
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A process an embedding host gives a ``sandbox.echo`` tool, as the
    agent socket does, and a session whose model calls it.
    *Do*: Run the Turn.
    *Assert*: The client gets one call naming its input and its caller, the
    model reads the client's output, and the history records the same result,
    the client's annotations included when it has any, on both paths.
    """
    # Prepare
    runner = _Runner(annotations)
    process = HarnessProcess(
        services=process_services,
        client_tools=ClientTools(
            definitions=[
                ClientToolDefinition(
                    namespace="sandbox", name="echo", model_access="direct"
                )
            ],
            runner=runner,
        ),
    )
    backend_contract_mistral_api.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, "echo", {"value": "hi"}),
            backend_contract_mistral_response("Done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=process,
    )
    session = await connection.host.open_session()

    # Do
    try:
        _ = [event async for event in session.act("echo it")]
    finally:
        await session.close()

    # Assert
    [call] = runner.calls
    assert (call.name, call.input, call.tool_call_id) == (
        "sandbox.echo",
        {"value": "hi"},
        "call-1",
    )
    assert call.call_id.startswith("client_tool:")
    assert call.caller is not None
    assert call.caller.session_id == session.session_id
    [message] = _tool_messages(backend_contract_mistral_api)
    assert message["content"] == json.dumps({"echo": "hi"})
    [effect] = _effects(session)
    assert effect.state.model_dump(exclude={"duration_ms"}) == {
        "status": "completed",
        "output": {
            "type": "success",
            "content": [{"type": "text", "text": message["content"]}],
            "structured_content": {"echo": "hi"},
            "_meta": {
                "approval": {
                    "approvalSource": "config",
                    "approvalType": "always",
                    "decision": "execute",
                },
                **annotations,
            },
        },
        "outputText": message["content"],
        "display": {
            "success": True,
            "verb": "",
            "message": "sandbox.echo",
            "warnings": [],
            "approvalNote": None,
            "suffix": "",
        },
        "decision": "execute",
        "approvalType": "always",
        "approvalSource": "config",
    }


class _BlockingRunner:
    """A client whose tool call never answers, until it is cancelled."""

    def __init__(self) -> None:
        self.calls: list[ClientToolCall] = []
        self.called = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def call_tool(self, call: ClientToolCall) -> ClientToolResult:
        self.calls.append(call)
        self.called.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        raise AssertionError("unreachable")


def _echo_tools(runner: _Runner | _BlockingRunner) -> ClientTools:
    return ClientTools(
        definitions=[
            ClientToolDefinition(
                namespace="sandbox", name="echo", model_access="direct"
            )
        ],
        runner=runner,
    )


@pytest.mark.asyncio
async def test_a_tool_call_a_stopped_process_left_never_runs_again(
    session_api_path: bool,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session whose model called ``sandbox.echo``, and a process
    that stops while the client runs it.
    *Do*: Resume the session in a new process.
    *Assert*: The new process never runs the call again: it reaches the model as
    a failed call.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, "echo", {"value": "hi"}),
            backend_contract_mistral_response("Done"),
            backend_contract_mistral_response("Done"),
        ]
    )
    first = _BlockingRunner()
    stopped = HarnessProcess(services=process_services, client_tools=_echo_tools(first))
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=stopped,
    )
    session = await connection.host.open_session()
    session_id = session.session_id
    turn = asyncio.create_task(_consume(session.act("echo it")))
    try:
        await asyncio.wait_for(first.called.wait(), 10)
    finally:
        # The process stops while the client runs the call.
        await stopped.close()
        turn.cancel()
        with contextlib.suppress(BaseException):
            await turn
        with contextlib.suppress(BaseException):
            await connection.host.close()

    # Do
    second = _Runner()
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=HarnessProcess(
            services=process_services, client_tools=_echo_tools(second)
        ),
    )
    try:
        resumed = await resumed_connection.host.resume_session(session_id)
        try:
            effect = await _settled_effect(resumed, "call-1")
        finally:
            await resumed.close()
    finally:
        await resumed_connection.host.close()

    # Assert
    assert len(first.calls) == 1
    assert second.calls == []
    assert isinstance(effect.state, FailedEffectState)
    # The direct path's runtime fails the call itself; on the Session API path
    # the runtime asks again and the app server answers that it was cut off.
    assert effect.state.error.code == (
        INTERRUPTED if session_api_path else "effect_recovery_failed"
    )


async def _consume(events: AsyncIterator[object]) -> None:
    async for _event in events:
        pass


async def _settled_effect(
    session: AppServerSession, tool_call_id: str
) -> PublicEffectEntry:
    """The effect of ``tool_call_id`` once it settled."""
    async with asyncio.timeout(10):
        while True:
            for entry in _effects(session):
                if entry.tool_call_id == tool_call_id and isinstance(
                    entry.state, CompletedEffectState | FailedEffectState
                ):
                    return entry
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_the_model_is_offered_the_same_app_server_tools_on_both_paths(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A process whose embedding host gives it ``sandbox.echo``, and a
    session that enables ``todo``.
    *Do*: Run a Turn.
    *Assert*: The model is offered Vibe's ``todo`` and the client's ``echo``
    with the same definitions on both paths: the Session API path's
    declaration in ``AgentHarnessState.tools`` reads as the Host registration does.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[backend_contract_mistral_response("Done")]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(enabled_tools=["todo"]),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=HarnessProcess(
            services=process_services, client_tools=_echo_tools(_Runner())
        ),
    )

    # Do
    try:
        session = await connection.host.open_session()
        try:
            _ = [event async for event in session.act("hi")]
        finally:
            await session.close()
    finally:
        await connection.host.close()

    # Assert
    body = json.loads(backend_contract_mistral_api.calls[-1].request.content)
    offered = {
        tool["function"]["name"]: tool["function"]
        for tool in body.get("tools", [])
        if tool["function"]["name"] in {"todo", "echo"}
    }
    assert offered == {
        "todo": {
            "name": "todo",
            "description": Todo.get_full_description(),
            "parameters": TodoArgs.model_json_schema(),
        },
        "echo": {"name": "echo", "description": "", "parameters": {"type": "object"}},
    }


@pytest.mark.asyncio
async def test_interrupting_a_turn_cancels_its_client_tool_call(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session whose model called ``sandbox.echo``, which the client
    is still running.
    *Do*: Interrupt the Turn.
    *Assert*: The client's call is cancelled, as Desktop's ``tools/cancel``
    needs, and the Turn ends.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, "echo", {"value": "hi"}),
            backend_contract_mistral_response("Done"),
        ]
    )
    runner = _BlockingRunner()
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=HarnessProcess(
            services=process_services, client_tools=_echo_tools(runner)
        ),
    )
    try:
        session = await connection.host.open_session()
        try:
            turn = asyncio.create_task(_consume(session.act("echo it")))
            await asyncio.wait_for(runner.called.wait(), 10)

            # Do
            await session.interrupt()
            await asyncio.wait_for(turn, 10)
        finally:
            await session.close()
    finally:
        await connection.host.close()

    # Assert
    assert runner.cancelled.is_set()


@pytest.mark.asyncio
async def test_a_subagent_calls_a_client_tool_as_itself(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A process an embedding host gives ``sandbox.echo``, and a
    session whose model spawns a subagent that calls it.
    *Do*: Run the root's Turn and wait for the subagent's call.
    *Assert*: The client's call names the subagent as its caller: its own
    session, its root and parent, and its name.
    """
    # Prepare
    runner = _Runner()

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.dumps(json.loads(request.content).get("messages", []))
        if "Echo for me" in messages:
            if '"role": "tool"' in messages:
                return backend_contract_mistral_response("Child done.")
            return _tool_call(
                backend_contract_mistral_response, "echo", {"value": "hi"}
            )
        if "call_spawn" in messages:
            return backend_contract_mistral_response("Parent started the subagent.")
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_spawn",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({
                            "code": (
                                "async function main() { return tools.agents.spawn({"
                                "name: 'helper', instructions: 'Do as asked.', "
                                "message: 'Echo for me'}); }"
                            )
                        }),
                    },
                }
            ],
        )

    backend_contract_mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=HarnessProcess(
            services=process_services, client_tools=_echo_tools(runner)
        ),
    )
    try:
        session = await connection.host.open_session()
        try:
            # Do
            _ = [event async for event in session.act("Delegate the echo")]
            async with asyncio.timeout(10):
                while not runner.calls:
                    await asyncio.sleep(0.02)
        finally:
            await session.close()
    finally:
        await connection.host.close()

    # Assert
    [call] = runner.calls
    assert call.caller is not None
    assert call.caller.session_id != session.session_id
    assert (
        call.caller.root_session_id,
        call.caller.parent_session_id,
        call.caller.name,
    ) == (session.session_id, session.session_id, "helper")


_REVIEWER = """\
description = "Reviews a diff and reports what it found"
agent_type = "subagent"
enabled_tools = ["read_file"]
"""


def _offered(request: httpx.Request) -> set[str]:
    """The names of the tools a model request offers."""
    return {
        tool["function"]["name"]
        for tool in json.loads(request.content).get("tools") or []
    }


@pytest.mark.asyncio
async def test_a_subagent_of_a_declared_agent_type_is_not_offered_client_tools(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A process an embedding host gives ``sandbox.echo``, a project
    agent type "reviewer" that enables only ``read_file``, and a session whose
    model spawns a subagent of that type.
    *Do*: Run the root's Turn and wait for the subagent's model request.
    *Assert*: The root is offered ``echo``; the subagent is offered neither
    ``echo`` nor Vibe's ``todo``, on both paths.
    """
    # Prepare
    agents = tmp_path / ".vibe" / "agents"
    agents.mkdir(parents=True)
    (agents / "reviewer.toml").write_text(_REVIEWER, encoding="utf-8")
    offered: dict[str, set[str]] = {}

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.dumps(json.loads(request.content).get("messages", []))
        if "call_spawn" in messages:
            return backend_contract_mistral_response("Parent started the subagent.")
        if "Review for me" in messages:
            offered["child"] = _offered(request)
            return backend_contract_mistral_response("Child done.")
        offered["root"] = _offered(request)
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_spawn",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({
                            "code": (
                                "async function main() { return tools.agents.spawn({"
                                "name: 'checker', config_name: 'reviewer', "
                                "message: 'Review for me'}); }"
                            )
                        }),
                    },
                }
            ],
        )

    backend_contract_mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), auto_approve=True, trust_workspace=True
        ),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=HarnessProcess(
            HarnessFilesManager(sources=("project",)),
            services=process_services,
            client_tools=_echo_tools(_Runner()),
        ),
    )
    try:
        session = await connection.host.open_session()
        try:
            # Do
            _ = [event async for event in session.act("Delegate the review")]
            async with asyncio.timeout(10):
                while "child" not in offered:
                    await asyncio.sleep(0.02)
        finally:
            await session.close()
    finally:
        await connection.host.close()

    # Assert
    assert "echo" in offered["root"]
    assert "read_file" in offered["child"]
    assert offered["child"].isdisjoint({"echo", "todo"})


@pytest.mark.asyncio
async def test_the_app_server_tools_still_run_after_the_agent_enters_a_worktree(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session in a git checkout, with ``sandbox.echo`` from its
    embedding host, whose model enters a worktree, then calls ``echo`` and
    ``todo``.
    *Do*: Run the Turn.
    *Assert*: The move replaced the session's context, and both tools still
    run from it after the move, as the session itself, on both paths.
    """
    # Prepare
    repo = Repo.init(tmp_path, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (tmp_path / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    runner = _Runner()
    backend_contract_mistral_api.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "enter_worktree",
                {"name": "fix login"},
            ),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "echo-1",
                        "index": 0,
                        "function": {"name": "echo", "arguments": "{}"},
                    },
                    {
                        "id": "todo-1",
                        "index": 1,
                        "function": {
                            "name": "todo",
                            "arguments": json.dumps({"action": "read"}),
                        },
                    },
                ],
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path),
            workspace_roots=[str(tmp_path)],
            enabled_tools=["todo", "enter_worktree"],
            auto_approve=True,
        ),
        capabilities=ClientCapabilities(agent_worktrees=True),
        process_services=process_services,
        process=HarnessProcess(
            services=process_services, client_tools=_echo_tools(runner)
        ),
    )

    # Do
    try:
        session = await connection.host.open_session()
        try:
            _ = [event async for event in session.act("fix the login bug")]
            cwd = Path(session.state.session.cwd or "")
        finally:
            await session.close()
    finally:
        await connection.host.close()

    # Assert
    assert cwd.resolve() != tmp_path.resolve()
    [call] = runner.calls
    assert call.caller is not None
    assert call.caller.session_id == session.session_id
    messages = {
        message["tool_call_id"]: message["content"]
        for message in _tool_messages(backend_contract_mistral_api)
    }
    assert messages["echo-1"] == json.dumps({"echo": "hi"})
    assert json.loads(messages["todo-1"])["verb"] == "Retrieved"


@pytest.mark.asyncio
async def test_a_client_tool_an_earlier_process_provided_is_not_offered_after_a_reopen(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session that ran a Turn in a process whose embedding host
    gave it ``sandbox.echo``, then closed.
    *Do*: Resume it in a process without that tool, and run a Turn whose model
    still calls ``echo``.
    *Assert*: The new process does not offer ``echo``, and the Turn ends: the
    call fails instead of waiting for a client that is gone.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Hello"),
            _tool_call(backend_contract_mistral_response, "echo", {"value": "hi"}),
            backend_contract_mistral_response("Done"),
        ]
    )
    first = HarnessProcess(
        services=process_services, client_tools=_echo_tools(_Runner())
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=first,
    )
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        _ = [event async for event in session.act("hi")]
        await session.close()
    finally:
        await connection.host.close()

    # Do
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
        process=HarnessProcess(services=process_services),
    )
    try:
        resumed = await resumed_connection.host.resume_session(session_id)
        try:
            async with asyncio.timeout(15):
                _ = [event async for event in resumed.act("echo it")]
        finally:
            await resumed.close()
    finally:
        await resumed_connection.host.close()

    # Assert
    offered = {
        tool["function"]["name"]
        for tool in json.loads(
            backend_contract_mistral_api.calls[1].request.content
        ).get("tools", [])
    }
    assert "echo" not in offered
    [message] = _tool_messages(backend_contract_mistral_api)
    assert message["content"]
