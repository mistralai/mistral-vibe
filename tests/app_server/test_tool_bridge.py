"""The tool bridge: the app server's tools declared and run through the Session API.

The ports are fakes; the end-to-end tests drive a real app server on the
Session API path (``test_client_tool_plugins.py``, ``backend_contract``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any, cast

from pydantic import BaseModel, JsonValue
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CallbackResult,
    ClientToolCallback,
    SessionCallback,
    ToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionReadResponse,
    SubagentsListResponse,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionCallbackRejectedError,
    SessionCallbackSettledError,
    SessionTurnConflictError,
)
from vibe.app_server._provided_tools import USER_QUESTION
from vibe.app_server._tool_bridge import (
    INTERRUPTED,
    INVALID_CALL,
    UNAVAILABLE,
    SessionToolBridge,
    callback_result,
    follow_tool_calls,
)
from vibe.app_server._tool_calls import (
    AppServerTools,
    ToolCall,
    ToolFailed,
    ToolOutcome,
    ToolSucceeded,
)

ROOT = "root-session"
CHILD = "child-session"


class Ports:
    """The bridge's ports: written tools, answers, and the calls it ran."""

    def __init__(self) -> None:
        self.written: list[list[ToolDefinition]] = []
        self.answers: list[tuple[str, CallbackResult]] = []
        self.calls: list[tuple[str, ToolCall]] = []
        self.write_error: Exception | None = None
        self.answer_error: Exception | None = None
        self.outcome: ToolOutcome = ToolSucceeded(text="done", output={"ok": True})
        self.release = asyncio.Event()
        self.release.set()
        self.answered = asyncio.Event()

    async def write_tools(self, tools: Sequence[ToolDefinition]) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.written.append(list(tools))

    async def answer(self, session_id: str, result: CallbackResult) -> None:
        if self.answer_error is not None:
            self.answered.set()
            raise self.answer_error
        self.answers.append((session_id, result))
        self.answered.set()

    async def run(self, session_id: str, call: ToolCall) -> ToolOutcome:
        self.calls.append((session_id, call))
        await self.release.wait()
        return self.outcome


def _bridge(ports: Ports) -> SessionToolBridge:
    return SessionToolBridge(
        root_session_id=ROOT,
        write_tools=ports.write_tools,
        answer=ports.answer,
        run=ports.run,
        owns=lambda namespace: namespace in {"vibe", "browser"},
    )


def _tool(name: str, namespace: str = "vibe") -> ToolDefinition:
    return ToolDefinition(namespace=namespace, name=name, model_access="direct")


def _callback(
    callback_id: str = "callback-1",
    name: str = "vibe.todo",
    *,
    turn_id: str | None = "turn-1",
    arguments: JsonValue = None,
) -> ClientToolCallback:
    return ClientToolCallback(
        id=callback_id,
        turn_id=turn_id,
        tool_call_id="call-1",
        name=name,
        input={"action": "read"} if arguments is None else arguments,
    )


@pytest.mark.asyncio
async def test_tools_are_written_once_until_they_change() -> None:
    """*Prepare*: A bridge that wrote ``todo``.
    *Do*: Declare ``todo`` again, then ``todo`` and ``cron``.
    *Assert*: Only the change is written.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)
    bridge.declare([_tool("todo")])
    await bridge.sync()

    # Do
    bridge.declare([_tool("todo")])
    await bridge.sync()
    bridge.declare([_tool("todo"), _tool("cron")])
    await bridge.sync()

    # Assert
    assert [[tool.name for tool in tools] for tools in ports.written] == [
        ["todo"],
        ["todo", "cron"],
    ]


@pytest.mark.asyncio
async def test_tools_a_running_turn_refuses_wait_for_the_next_sync() -> None:
    """*Prepare*: A bridge whose runtime refuses a write while a Turn runs.
    *Do*: Declare ``todo`` and sync, then sync again once the Turn ended.
    *Assert*: The first sync leaves the tools pending; the second writes them.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)
    ports.write_error = SessionTurnConflictError("a Turn runs")

    # Do
    bridge.declare([_tool("todo")])
    await bridge.sync()
    written_during_turn = list(ports.written)
    ports.write_error = None
    await bridge.sync()
    await bridge.sync()

    # Assert
    assert written_during_turn == []
    assert [[tool.name for tool in tools] for tools in ports.written] == [["todo"]]


@pytest.mark.asyncio
async def test_a_call_runs_once_and_its_answer_is_the_tool_result() -> None:
    """*Prepare*: A bridge.
    *Do*: Open the same ``vibe.todo`` callback twice, as a repeated event would.
    *Assert*: The tool runs once with the callback's call, and the answer
    carries its result as the direct path's executor gives it.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)

    # Do
    bridge.opened(ROOT, _callback())
    bridge.opened(ROOT, _callback())
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert ports.calls == [
        (
            ROOT,
            ToolCall(
                invocation_id="callback-1",
                tool_call_id="call-1",
                turn_id="turn-1",
                group="vibe",
                tool="todo",
                arguments={"action": "read"},
            ),
        )
    ]
    assert ports.answers == [
        (
            ROOT,
            CallbackResult.model_validate({
                "callbackId": "callback-1",
                "output": {"ok": True},
                "content": [{"type": "text", "text": "done"}],
            }),
        )
    ]
    await bridge.close()


@pytest.mark.asyncio
async def test_a_call_of_a_namespace_no_client_provides_fails_unavailable() -> None:
    """*Prepare*: A bridge whose process provides ``vibe`` and ``browser``.
    *Do*: Open a callback of an ``other.lookup`` tool, as one an earlier
    process declared.
    *Assert*: Nothing runs, and the call fails as ``client_tool_unavailable``
    instead of waiting for an answer that never comes.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)

    # Do
    bridge.opened(ROOT, _callback(name="other.lookup"))
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert ports.calls == []
    [(_, result)] = ports.answers
    assert result.error is not None
    assert result.error.code == UNAVAILABLE
    await bridge.close()


@pytest.mark.asyncio
async def test_a_call_left_open_by_a_stopped_process_is_answered_interrupted() -> None:
    """*Prepare*: A bridge starting on a Session whose ``vibe.start_session``
    callback is already open.
    *Do*: Adopt the open callbacks.
    *Assert*: The callback is answered ``interrupted`` and the tool never runs.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)

    # Do
    bridge.adopt_open(ROOT, [_callback(name="vibe.start_session")])
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert ports.calls == []
    [(session_id, result)] = ports.answers
    assert session_id == ROOT
    assert result.error is not None
    assert result.error.code == INTERRUPTED


@pytest.mark.asyncio
async def test_a_closed_callback_stops_its_call() -> None:
    """*Prepare*: A ``browser.echo`` call still running.
    *Do*: Resolve its callback, as an interrupted Turn does.
    *Assert*: The call is cancelled and never answered.
    """
    # Prepare
    ports = Ports()
    ports.release.clear()
    bridge = _bridge(ports)
    bridge.opened(ROOT, _callback(name="browser.echo"))
    await asyncio.sleep(0)

    # Do
    bridge.resolved("callback-1")
    await asyncio.sleep(0)
    ports.release.set()
    await asyncio.sleep(0)

    # Assert
    assert len(ports.calls) == 1
    assert ports.answers == []
    await bridge.close()


@pytest.mark.asyncio
async def test_a_late_answer_the_runtime_refuses_is_dropped() -> None:
    """*Prepare*: A runtime that refuses an answer to a callback already closed.
    *Do*: Run a call.
    *Assert*: The refusal is not raised: the bridge keeps running calls.
    """
    # Prepare
    ports = Ports()
    ports.answer_error = SessionCallbackSettledError("closed")
    bridge = _bridge(ports)

    # Do
    bridge.opened(ROOT, _callback())
    await asyncio.wait_for(ports.answered.wait(), 5)
    ports.answer_error = None
    ports.answered.clear()
    bridge.opened(ROOT, _callback(callback_id="callback-2"))
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert [result.callback_id for _, result in ports.answers] == ["callback-2"]
    await bridge.close()


def test_a_failure_answers_the_error_the_direct_path_returns() -> None:
    """*Prepare*: A failed outcome with details.
    *Do*: Build its answer.
    *Assert*: The answer's error keeps the code, message and details.
    """
    # Prepare
    outcome = ToolFailed("tool_failed", "No such session", {"reason": "unknown"})

    # Do
    result = callback_result("callback-1", outcome)

    # Assert
    assert result.error is not None
    assert (result.error.code, result.error.message, result.error.details) == (
        "tool_failed",
        "No such session",
        {"reason": "unknown"},
    )
    assert result.content is None


@pytest.mark.asyncio
async def test_the_roots_question_to_the_user_is_left_to_the_user() -> None:
    """*Prepare*: A bridge.
    *Do*: Open, and adopt as left open, the root's ``ui.ask_user_question``
    callbacks.
    *Assert*: Nothing runs and nothing is answered: the user answers them.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)

    # Do
    bridge.opened(ROOT, _callback(name=USER_QUESTION))
    bridge.adopt_open(ROOT, [_callback(callback_id="callback-2", name=USER_QUESTION)])
    await asyncio.sleep(0)

    # Assert
    assert ports.calls == []
    assert ports.answers == []
    await bridge.close()


@pytest.mark.asyncio
async def test_a_subagents_question_to_the_user_fails_without_asking() -> None:
    """*Prepare*: A bridge.
    *Do*: Open a subagent's ``ui.ask_user_question`` callback.
    *Assert*: Nothing runs, and the call fails: a subagent has no user to ask.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)

    # Do
    bridge.opened(CHILD, _callback(name=USER_QUESTION))
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert ports.calls == []
    [(session_id, result)] = ports.answers
    assert session_id == CHILD
    assert result.error is not None
    assert result.error.code == "tool_failed"
    await bridge.close()


@pytest.mark.asyncio
async def test_a_subagent_cannot_call_a_root_only_tool() -> None:
    """*Prepare*: App server tools where ``vibe.update_goal`` is root-only.
    *Do*: Run it for a subagent, then for the root.
    *Assert*: The subagent's call fails without running; the root's runs.
    """
    # Prepare
    ran: list[str] = []

    def factory(session_id: str):
        async def run(call: ToolCall) -> ToolOutcome:
            ran.append(session_id)
            return ToolSucceeded(text="ok")

        return run

    tools = AppServerTools(
        runners={"vibe": factory}, root_only=frozenset({"vibe.update_goal"})
    )
    run = tools.session_runner(ROOT)
    call = ToolCall(
        invocation_id="i",
        tool_call_id="c",
        turn_id="t",
        group="vibe",
        tool="update_goal",
    )

    # Do
    child_outcome = await run(CHILD, call)
    root_outcome = await run(ROOT, call)

    # Assert
    assert isinstance(child_outcome, ToolFailed)
    assert root_outcome == ToolSucceeded(text="ok")
    assert ran == [ROOT]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("turn_id", "arguments"),
    [("turn-1", ["not", "an", "object"]), (None, {"action": "read"})],
    ids=["input-not-an-object", "no-turn"],
)
async def test_a_malformed_call_fails_without_running(
    turn_id: str | None, arguments: JsonValue
) -> None:
    """*Prepare*: A bridge.
    *Do*: Open a ``vibe.todo`` callback whose input is not an object, or that
    names no Turn.
    *Assert*: The tool never runs, and the model reads an ``invalid_arguments``
    failure instead.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)

    # Do
    bridge.opened(ROOT, _callback(turn_id=turn_id, arguments=arguments))
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert ports.calls == []
    [(_, result)] = ports.answers
    assert result.error is not None
    assert result.error.code == INVALID_CALL
    await bridge.close()


def test_an_outcome_without_metadata_answers_none() -> None:
    """*Prepare*: Successes whose ``meta`` is None, empty, or set.
    *Do*: Build their answers.
    *Assert*: None and empty both answer no ``meta``, as the direct path's
    result reads them; a set one is kept.
    """
    # Prepare
    outcomes = [
        ToolSucceeded(text="ok"),
        ToolSucceeded(text="ok", meta={}),
        ToolSucceeded(text="ok", meta={"trace": "t1"}),
    ]

    # Do
    metas = [callback_result("callback-1", outcome).meta for outcome in outcomes]

    # Assert
    assert metas == [None, None, {"trace": "t1"}]


class _State:
    def __init__(self, active_callbacks: list[SessionCallback]) -> None:
        self.active_callbacks = active_callbacks


class _LosingTransport:
    """A root Session whose first stream fails, then ends once read again.

    Each read finds the callbacks of ``reads`` open, in order.
    """

    session_id = ROOT

    def __init__(self, reads: list[list[SessionCallback]]) -> None:
        self._reads = reads
        self.streams = 0

    children: list[list[str] | None] | None = None
    """The subagents each list finds, in order; a None entry fails the list."""
    child_callbacks: dict[str, list[SessionCallback]] | None = None
    fail_first_stream = True

    async def request(
        self, method: str, params: BaseModel, response: type[BaseModel]
    ) -> BaseModel:
        if response is SubagentsListResponse:
            listed = self.children.pop(0) if self.children else []
            if listed is None:
                raise ConnectionError("could not list the subagents")
            return SubagentsListResponse.model_construct(
                items=[_Item(session=_Item(id=child_id)) for child_id in listed],
                next_cursor=None,
            )
        assert method == "app_server/session/read"
        state = _State(active_callbacks=self._reads.pop(0))
        return SessionReadResponse.model_construct(
            state=state, last_event_id=f"event-{len(self._reads)}"
        )

    async def read_with_extensions(self, params: Any) -> tuple[Any, Any]:
        callbacks = (self.child_callbacks or {}).get(params.session_id, [])
        read = SessionReadResponse.model_construct(
            state=_State(active_callbacks=callbacks), last_event_id="child-event"
        )
        return read, None

    async def read_stream(self, params: Any) -> AsyncIterator[Any]:
        if params.session_id != ROOT:
            return
        self.streams += 1
        if self.streams == 1 and self.fail_first_stream:
            raise ConnectionError("lost the stream")
        return
        yield


class _Item:
    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)


@pytest.mark.asyncio
async def test_a_lost_stream_is_read_again_and_runs_the_calls_opened_since() -> None:
    """*Prepare*: A Session that a stopped process left with an open
    ``vibe.todo`` call, whose stream fails once the bridge follows it.
    *Do*: Follow its tool calls; the read after the failure finds the old call
    and a new one open.
    *Assert*: The old call is answered ``interrupted`` once and never runs; the
    new one runs, then the follow ends with the Session's stream.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)
    left = _callback("callback-left")
    new = _callback("callback-new")
    transport = _LosingTransport([[left], [left, new]])
    prepared: list[None] = []

    async def prepare() -> None:
        prepared.append(None)

    # Do
    await asyncio.wait_for(
        follow_tool_calls(
            bridge, cast(Any, transport), prepare=prepare, retry_seconds=0
        ),
        5,
    )
    while len(ports.answers) < 2:
        await asyncio.wait_for(ports.answered.wait(), 5)
        ports.answered.clear()

    # Assert
    assert len(prepared) == 2
    assert [call.invocation_id for _, call in ports.calls] == ["callback-new"]
    answers = {result.callback_id: result for _, result in ports.answers}
    assert set(answers) == {"callback-left", "callback-new"}
    left_error = answers["callback-left"].error
    assert left_error is not None and left_error.code == INTERRUPTED
    assert answers["callback-new"].error is None
    await bridge.close()


@pytest.mark.asyncio
async def test_a_refused_answer_is_sent_again_not_run_again() -> None:
    """*Prepare*: A runtime that refuses the first answer, as it does while
    unreachable, though the Session's stream stays up.
    *Do*: Open a ``vibe.todo`` call.
    *Assert*: The tool runs once, and its answer is sent again until the
    runtime takes it.
    """
    # Prepare
    ports = Ports()
    refused = 0

    async def answer_once_refused(session_id: str, result: CallbackResult) -> None:
        nonlocal refused
        if refused == 0:
            refused += 1
            raise ConnectionError("unreachable")
        await ports.answer(session_id, result)

    bridge = SessionToolBridge(
        root_session_id=ROOT,
        write_tools=ports.write_tools,
        answer=answer_once_refused,
        run=ports.run,
        owns=lambda namespace: namespace == "vibe",
        retry_seconds=0,
    )

    # Do
    bridge.opened(ROOT, _callback("callback-ran"))
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert refused == 1
    assert [call.invocation_id for _, call in ports.calls] == ["callback-ran"]
    [(_, result)] = ports.answers
    assert (result.callback_id, result.error) == ("callback-ran", None)
    await bridge.close()


@pytest.mark.asyncio
async def test_a_subagent_first_read_after_a_lost_stream_never_runs_its_open_calls() -> (
    None
):
    """*Prepare*: A Session whose subagents cannot be listed at the first read,
    which fails that read; the read after the failure lists a subagent with an
    open ``vibe.todo`` call.
    *Do*: Follow the tool calls.
    *Assert*: The subagent's call is answered ``interrupted`` and never runs:
    the bridge never saw that subagent start, so a stopped process may have run
    it.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)
    left = _callback("callback-child")
    transport = _LosingTransport([[], []])
    transport.children = [None, [CHILD]]
    transport.fail_first_stream = False
    transport.child_callbacks = {CHILD: [left]}

    async def prepare() -> None:
        pass

    # Do
    await asyncio.wait_for(
        follow_tool_calls(
            bridge, cast(Any, transport), prepare=prepare, retry_seconds=0
        ),
        5,
    )
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert ports.calls == []
    [(session_id, result)] = ports.answers
    assert session_id == CHILD
    assert result.error is not None and result.error.code == INTERRUPTED
    await bridge.close()


@pytest.mark.asyncio
async def test_a_failed_start_still_runs_the_roots_later_calls() -> None:
    """*Prepare*: A Session whose subagents cannot be listed at the first read,
    which a stopped process left with an open ``vibe.todo`` call; the read after
    that failure finds it and a new root call open.
    *Do*: Follow the tool calls.
    *Assert*: The old call is answered ``interrupted`` once; the new one runs,
    since the root was read before the failure.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)
    left = _callback("callback-left")
    new = _callback("callback-new")
    transport = _LosingTransport([[left], [left, new]])
    transport.children = [None, []]
    transport.fail_first_stream = False

    async def prepare() -> None:
        pass

    # Do
    await asyncio.wait_for(
        follow_tool_calls(
            bridge, cast(Any, transport), prepare=prepare, retry_seconds=0
        ),
        5,
    )
    while len(ports.answers) < 2:
        await asyncio.wait_for(ports.answered.wait(), 5)
        ports.answered.clear()

    # Assert
    assert [call.invocation_id for _, call in ports.calls] == ["callback-new"]
    answers = {result.callback_id: result for _, result in ports.answers}
    left_error = answers["callback-left"].error
    assert left_error is not None and left_error.code == INTERRUPTED
    assert answers["callback-new"].error is None
    assert len(ports.answers) == 2
    await bridge.close()


@pytest.mark.asyncio
async def test_a_call_closed_while_the_stream_was_lost_is_stopped() -> None:
    """*Prepare*: A ``browser.echo`` call still running when the stream is lost,
    and its Turn interrupted meanwhile, so no event tells the bridge.
    *Do*: Read the Session again; its callback is no longer open.
    *Assert*: The call is cancelled and never answered.
    """
    # Prepare
    ports = Ports()
    ports.release.clear()
    bridge = _bridge(ports)
    bridge.found_open(ROOT, [])
    bridge.opened(ROOT, _callback(name="browser.echo"))
    await asyncio.sleep(0)

    # Do
    bridge.found_open(ROOT, [])
    await asyncio.sleep(0)
    ports.release.set()
    await asyncio.sleep(0)

    # Assert
    assert len(ports.calls) == 1
    assert ports.answers == []
    await bridge.close()


@pytest.mark.asyncio
async def test_an_answer_the_runtime_refuses_for_good_is_not_sent_again() -> None:
    """*Prepare*: A runtime that rejects an answer as not fitting its callback.
    *Do*: Run a call.
    *Assert*: The answer is sent once: no later attempt can change a rejection.
    """
    # Prepare
    ports = Ports()
    attempts = 0

    async def rejecting(session_id: str, result: CallbackResult) -> None:
        nonlocal attempts
        attempts += 1
        ports.answered.set()
        raise SessionCallbackRejectedError("does not fit")

    bridge = SessionToolBridge(
        root_session_id=ROOT,
        write_tools=ports.write_tools,
        answer=rejecting,
        run=ports.run,
        owns=lambda namespace: namespace == "vibe",
        retry_seconds=0,
    )

    # Do
    bridge.opened(ROOT, _callback())
    await asyncio.wait_for(ports.answered.wait(), 5)
    for _ in range(5):
        await asyncio.sleep(0)

    # Assert
    assert attempts == 1
    await bridge.close()


@pytest.mark.asyncio
async def test_an_answer_refused_every_time_is_given_up_after_its_attempts() -> None:
    """*Prepare*: A runtime that refuses every answer with a transient error.
    *Do*: Run a call and let the bridge retry.
    *Assert*: The answer is sent a bounded number of times, then given up.
    """
    # Prepare
    ports = Ports()
    attempts = 0

    async def unreachable(session_id: str, result: CallbackResult) -> None:
        nonlocal attempts
        attempts += 1
        raise ConnectionError("unreachable")

    bridge = SessionToolBridge(
        root_session_id=ROOT,
        write_tools=ports.write_tools,
        answer=unreachable,
        run=ports.run,
        owns=lambda namespace: namespace == "vibe",
        retry_seconds=0,
    )

    # Do
    bridge.opened(ROOT, _callback())
    async with asyncio.timeout(5):
        while bridge._calls:  # pyright: ignore[reportPrivateUsage]
            await asyncio.sleep(0.01)

    # Assert
    assert attempts == 10
    await bridge.close()
