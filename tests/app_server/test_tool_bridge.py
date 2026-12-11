"""The tool bridge: the app server's tools declared and run through the Session API.

The ports are fakes; the end-to-end tests drive a real app server on the
Session API path (``test_client_tool_plugins.py``, ``backend_contract``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CallbackResult,
    ClientToolCallback,
    ToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionCallbackRejectedError,
    SessionCallbackSettledError,
    SessionConfigRejectedError,
    SessionTurnConflictError,
)
from vibe.app_server._config_errors import CORE_COMPACTION_THRESHOLD
from vibe.app_server._provided_tools import USER_QUESTION
from vibe.app_server._tool_bridge import (
    INTERRUPTED,
    INVALID_CALL,
    UNAVAILABLE,
    SessionToolBridge,
    callback_result,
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

    async def write_tools(self, tools: Sequence[ToolDefinition]) -> bool:
        if self.write_error is not None:
            raise self.write_error
        self.written.append(list(tools))
        return True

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


@pytest.mark.asyncio
async def test_a_second_read_after_a_lost_stream_runs_only_the_calls_opened_since() -> (
    None
):
    """*Prepare*: A Session that a stopped process left with an open
    ``vibe.todo`` call, read once at attach.
    *Do*: Read it again with the old call and a new one open.
    *Assert*: The old call is answered ``interrupted`` once and never runs; the
    new one runs.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)
    left = _callback("callback-left")
    new = _callback("callback-new")

    # Do
    bridge.found_open(ROOT, [left])
    bridge.found_open(ROOT, [left, new])
    while len(ports.answers) < 2:
        await asyncio.wait_for(ports.answered.wait(), 5)
        ports.answered.clear()

    # Assert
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
    """*Prepare*: A subagent the bridge never saw start, first discovered on a
    later read with an open ``vibe.todo`` call.
    *Do*: Report the subagent's open callbacks via ``found_open``.
    *Assert*: The subagent's call is answered ``interrupted`` and never runs:
    the bridge never saw that subagent start, so a stopped process may have run
    it.
    """
    # Prepare
    ports = Ports()
    bridge = _bridge(ports)
    left = _callback("callback-child")

    # Do
    bridge.found_open(ROOT, [])
    bridge.found_open(CHILD, [left])
    await asyncio.wait_for(ports.answered.wait(), 5)

    # Assert
    assert ports.calls == []
    [(session_id, result)] = ports.answers
    assert session_id == CHILD
    assert result.error is not None and result.error.code == INTERRUPTED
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


@pytest.mark.asyncio
async def test_replayed_callback_after_resolution_does_not_run_twice() -> None:
    """*Prepare*: A bridge that runs and resolves a client_tool callback.
    *Do*: Replay ``opened`` for the same callback ID (e.g. across a stream handoff).
    *Assert*: The tool runs only once.
    """
    ports = Ports()
    bridge = _bridge(ports)
    callback = _callback(callback_id="callback-replay")

    bridge.opened(ROOT, callback)
    await asyncio.wait_for(ports.answered.wait(), 5)
    bridge.resolved(callback.id)

    bridge.opened(ROOT, callback)
    await asyncio.sleep(0.05)

    assert len(ports.calls) == 1
    assert len(ports.answers) == 1
    await bridge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_groups", "refused_groups", "expected_kept", "expected_refused"),
    [
        (["bad"], {"bad"}, ["vibe"], ("bad",)),
        (["good1", "bad", "good2"], {"bad"}, ["vibe", "good1", "good2"], ("bad",)),
        (["bad1", "bad2"], {"bad1", "bad2"}, ["vibe"], ("bad1", "bad2")),
    ],
)
async def test_sync_excludes_refused_client_tool_groups_with_warning(
    caplog: pytest.LogCaptureFixture,
    client_groups: list[str],
    refused_groups: set[str],
    expected_kept: list[str],
    expected_refused: tuple[str, ...],
) -> None:
    """*Prepare*: A runtime that rejects specific client tool groups.
    *Do*: Sync with ``drop_refused`` naming the client groups, then sync again.
    *Assert*: Refused groups are excluded with warnings, valid groups and Vibe's
    own tools are written, and a follow-up sync is a no-op.
    """
    ports = Ports()
    written_batches: list[list[str | None]] = []

    async def write_tools(tools: Sequence[ToolDefinition]) -> bool:
        namespaces = [t.namespace for t in tools]
        bad = [ns for ns in namespaces if ns in refused_groups]
        if bad:
            raise SessionConfigRejectedError(
                f"unsupported group: {bad[0]}", code="invalid_tool"
            )
        written_batches.append(namespaces)
        return True

    bridge = SessionToolBridge(
        root_session_id=ROOT,
        write_tools=write_tools,
        answer=ports.answer,
        run=ports.run,
        owns=lambda namespace: True,
    )
    defs = [_tool("todo", "vibe"), *(_tool("act", ns) for ns in client_groups)]
    bridge.declare(defs)

    with caplog.at_level("WARNING", logger="vibe.app_server._tool_bridge"):
        dropped = await bridge.sync(drop_refused=frozenset(client_groups))

    assert dropped == expected_refused
    assert written_batches[-1] == expected_kept
    for ns in expected_refused:
        assert any(ns in record.message for record in caplog.records)

    # Subsequent sync does not retry the excluded groups.
    count_before = len(written_batches)
    assert await bridge.sync() == ()
    assert len(written_batches) == count_before
    await bridge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_refused", [frozenset(), frozenset({"client"})])
async def test_sync_raises_when_required_tools_or_no_drop_refused(
    drop_refused: frozenset[str],
) -> None:
    """*Prepare*: A runtime that refuses Vibe's own tools (or ``drop_refused`` is empty).
    *Do*: Sync.
    *Assert*: ``SessionConfigRejectedError`` propagates.
    """
    ports = Ports()

    async def reject_all(tools: Sequence[ToolDefinition]) -> bool:
        raise SessionConfigRejectedError("refused", code="invalid_tool")

    bridge = SessionToolBridge(
        root_session_id=ROOT,
        write_tools=reject_all,
        answer=ports.answer,
        run=ports.run,
        owns=lambda namespace: True,
    )
    bridge.declare([_tool("todo", "vibe"), _tool("act", "client")])

    with pytest.raises(SessionConfigRejectedError):
        await bridge.sync(drop_refused=drop_refused)
    await bridge.close()


class _CoreRefusal(ValueError):
    """Core's refusal as the local runtime raises it, ``field`` naming the setting."""

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field


def _threshold_bridge(client_groups: list[str]) -> SessionToolBridge:
    """A bridge whose runtime refuses group ``bad`` as a tool group, group
    ``ctx`` on Core's instructions room and group ``big`` on Core's compaction
    threshold; Vibe's own tools fit.
    """
    ports = Ports()

    async def write_tools(tools: Sequence[ToolDefinition]) -> bool:
        namespaces = {t.namespace for t in tools}
        if "bad" in namespaces:
            raise SessionConfigRejectedError("bad group", code="invalid_tools")
        if "ctx" in namespaces:
            refusal = _CoreRefusal("refused", "settings.context")
            raise SessionConfigRejectedError("ctx", code="invalid_tools") from refusal
        if "big" in namespaces:
            refusal = _CoreRefusal("refused", CORE_COMPACTION_THRESHOLD)
            raise SessionConfigRejectedError("big", code="invalid_tools") from refusal
        return True

    bridge = SessionToolBridge(
        root_session_id=ROOT,
        write_tools=write_tools,
        answer=ports.answer,
        run=ports.run,
        owns=lambda namespace: True,
    )
    bridge.declare([_tool("todo", "vibe"), *(_tool("act", ns) for ns in client_groups)])
    return bridge


@pytest.mark.asyncio
@pytest.mark.parametrize("client_groups", [["big"], ["bad", "big"]])
async def test_sync_raises_when_core_refuses_the_threshold(
    client_groups: list[str],
) -> None:
    """*Prepare*: A runtime that refuses ``big`` on Core's compaction threshold.
    *Do*: Sync with ``raise_threshold_refusal``, as the session's open does.
    *Assert*: The threshold refusal propagates instead of dropping ``big``: the
    user fixes the threshold in the configuration.
    """
    bridge = _threshold_bridge(client_groups)

    with pytest.raises(SessionConfigRejectedError, match="^big$"):
        await bridge.sync(
            drop_refused=frozenset(client_groups), raise_threshold_refusal=True
        )
    await bridge.close()


@pytest.mark.asyncio
async def test_sync_after_open_drops_a_group_over_the_threshold() -> None:
    """*Prepare*: A runtime that refuses ``big`` on Core's compaction threshold.
    *Do*: Sync without ``raise_threshold_refusal``, as a sync after the open does.
    *Assert*: ``big`` is dropped and Vibe's tools are still written.
    """
    bridge = _threshold_bridge(["big"])

    assert await bridge.sync(drop_refused=frozenset({"big"})) == ("big",)
    await bridge.close()


@pytest.mark.asyncio
async def test_sync_at_open_drops_a_group_core_refuses_for_another_setting() -> None:
    """*Prepare*: A runtime that refuses ``ctx`` on Core's instructions room.
    *Do*: Sync with ``raise_threshold_refusal``, as the session's open does.
    *Assert*: ``ctx`` is dropped as before: only the threshold refusal is raised.
    """
    bridge = _threshold_bridge(["ctx"])

    assert await bridge.sync(
        drop_refused=frozenset({"ctx"}), raise_threshold_refusal=True
    ) == ("ctx",)
    await bridge.close()


@pytest.mark.asyncio
async def test_sync_after_open_still_updates_vibe_tools_when_client_group_refused() -> (
    None
):
    """*Prepare*: A runtime that refuses client group ``bad``.
    *Do*: Sync on open (dropping ``bad``), then re-declare updated Vibe tools
    alongside ``bad`` and sync with ``drop_refused``.
    *Assert*: The updated Vibe tools are written rather than failing.
    """
    ports = Ports()
    written: list[list[tuple[str | None, str]]] = []

    async def write_tools(tools: Sequence[ToolDefinition]) -> bool:
        if any(t.namespace == "bad" for t in tools):
            raise SessionConfigRejectedError("bad group", code="invalid_tool")
        written.append([(t.namespace, t.name) for t in tools])
        return True

    bridge = SessionToolBridge(
        root_session_id=ROOT,
        write_tools=write_tools,
        answer=ports.answer,
        run=ports.run,
        owns=lambda namespace: True,
    )
    bridge.declare([_tool("todo", "vibe"), _tool("act", "bad")])
    assert await bridge.sync(drop_refused=frozenset({"bad"})) == ("bad",)
    assert written[-1] == [("vibe", "todo")]

    bridge.declare([_tool("todo", "vibe"), _tool("cron", "vibe"), _tool("act", "bad")])
    assert await bridge.sync(drop_refused=frozenset({"bad"})) == ("bad",)
    assert written[-1] == [("vibe", "todo"), ("vibe", "cron")]
    await bridge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_groups", "refused_groups", "expected_kept"),
    [(["bad"], {"bad"}, ["vibe"]), (["good", "bad"], {"bad"}, ["vibe", "good"])],
)
async def test_target_start_excludes_refused_client_tool_groups_with_warning(
    caplog: pytest.LogCaptureFixture,
    client_groups: list[str],
    refused_groups: set[str],
    expected_kept: list[str],
) -> None:
    """*Prepare*: A target runtime whose ``session/start`` and ``config/write``
    refuse ``refused_groups``.
    *Do*: Run ``_start_with_required_fallback`` and
    ``_probe_refused_client_tools``.
    *Assert*: The Session starts without the refused client group, keeps valid
    client groups and Vibe's own tools, and logs a warning.
    """
    from types import SimpleNamespace

    from mistralai.vibe.harness.app_server.session.models import AgentConfig
    from mistralai.vibe.harness.app_server.session.procedures import ConfigReadResponse

    from mistralai_vibe_local_harness.vibe import HarnessConfigurationRejectedError
    from vibe.app_server._target_session_store import (
        _probe_refused_client_tools,
        _start_with_required_fallback,
        _target_tools,
    )

    tools = (_tool("todo", "vibe"), *(_tool("act", ns) for ns in client_groups))
    base_config = AgentConfig(tools=_target_tools(tools))
    stored_config = base_config

    async def request(method: str, params: object, response_type: object) -> object:
        nonlocal stored_config
        if method == "app_server/session/start":
            cfg = params.agent_config  # type: ignore[attr-defined]
            namespaces = [t.namespace for t in (cfg.tools or ())]
            if any(ns in refused_groups for ns in namespaces):
                raise HarnessConfigurationRejectedError("refused client tool")
            stored_config = cfg
            return SimpleNamespace(session_id=ROOT, last_event_id="1")
        if method == "app_server/session/config/read":
            return ConfigReadResponse(config=stored_config)
        if method == "app_server/session/config/write":
            cfg = params.config  # type: ignore[attr-defined]
            namespaces = [t.namespace for t in (cfg.tools or ())]
            if any(ns in refused_groups for ns in namespaces):
                raise HarnessConfigurationRejectedError("refused client tool")
            stored_config = cfg
            return SimpleNamespace(config=stored_config)
        raise AssertionError(f"unexpected method: {method}")

    attachment = SimpleNamespace(request=request)
    with caplog.at_level("WARNING", logger="vibe.app_server._target_session_store"):
        started, started_tools, fallback_error = await _start_with_required_fallback(
            attachment,  # type: ignore[arg-type]
            ROOT,
            base_config,
            tools,
        )
        assert [t.namespace for t in started_tools] == ["vibe"]
        assert fallback_error is not None
        kept = await _probe_refused_client_tools(
            attachment,  # type: ignore[arg-type]
            ROOT,
            tools,
            fallback_error,
        )

    assert started.last_event_id == "1"
    assert kept is not None
    assert [t.namespace for t in kept] == expected_kept
    assert [t.namespace for t in (stored_config.tools or ())] == expected_kept
    for ns in refused_groups:
        assert any(ns in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_probe_returns_none_when_try_write_returns_false_mid_probe() -> None:
    """*Prepare*: ``probe_optional_tool_groups`` with two optional groups where
    ``try_write`` accepts the first group and returns ``False`` on the second.
    *Do*: Probe the optional groups with ``required_written=True``, and also
    run ``SessionToolBridge.sync`` under the same mid-probe ``False``.
    *Assert*: ``probe_optional_tool_groups`` returns ``None``, and
    ``SessionToolBridge.sync`` does not drop unprobed groups from ``_wanted``.
    """
    import logging

    from vibe.app_server._tool_bridge import probe_optional_tool_groups

    tools = (_tool("todo", "vibe"), _tool("act", "first"), _tool("act", "second"))
    calls = 0

    async def stop_mid_probe(candidate: Sequence[ToolDefinition]) -> bool:
        nonlocal calls
        calls += 1
        return calls == 1

    result = await probe_optional_tool_groups(
        tools,
        frozenset({"first", "second"}),
        try_write=stop_mid_probe,
        rejected=SessionConfigRejectedError,
        session_id=ROOT,
        initial_error=SessionConfigRejectedError("refused", code="invalid_tool"),
        required_written=True,
        log=logging.getLogger(__name__),
    )
    assert result is None

    sync_calls = 0

    async def write_tools(candidate: Sequence[ToolDefinition]) -> bool:
        nonlocal sync_calls
        sync_calls += 1
        if sync_calls == 1:
            raise SessionConfigRejectedError("refused", code="invalid_tool")
        # Accept required + first, then return False on second.
        return sync_calls < 4

    ports = Ports()
    bridge = SessionToolBridge(
        root_session_id=ROOT,
        write_tools=write_tools,
        answer=ports.answer,
        run=ports.run,
        owns=lambda namespace: True,
    )
    bridge.declare(tools)
    dropped = await bridge.sync(drop_refused=frozenset({"first", "second"}))
    assert dropped == ()
    assert bridge._wanted == tools
    assert bridge._written is None
    await bridge.close()
