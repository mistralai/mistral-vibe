"""How target runtime events become a root Session's records."""

from __future__ import annotations

from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime.completion.models import (
    AgentCompletionRequest,
    CompletionSamplingParams,
)
from mistralai.vibe.harness.runtime.observability import (
    AgentOperationStarted,
    ContextCompactionFinished,
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelOperationStarted,
    ToolOperationFailed,
    ToolOperationFinished,
)

from vibe.app_server._target_observations import (
    CompactionRecord,
    ModelAttemptRecord,
    TargetObservationQueue,
    TargetObservations,
    ToolOutcomeRecord,
)


def _model_attempt(
    observations: TargetObservations, session_id: str, turn_id: str
) -> ModelAttemptFinished:
    context = observations.context(session_id=session_id, turn_id=turn_id)
    assert context is not None
    return ModelAttemptFinished(
        action_id="action-1",
        turn_id=turn_id,
        context=context,
        model="model",
        provider="mistral",
        call_type="main_call",
        outcome="completed",
        duration_seconds=1.0,
        stop_reason="stop",
    )


def _failed_tool(turn_id: str, call_id: str = "call-1") -> ToolOperationFinished:
    return ToolOperationFinished(
        action_id="action-2",
        turn_id=turn_id,
        call_id=call_id,
        tool_name="file_system.bash",
        category="runtime_builtin",
        duration_seconds=0.5,
        outcome=ToolOperationFailed(
            result=core_protocol.ToolFailureResult(
                content=[core_protocol.TextContentBlock(text="secret output")],
                error=core_protocol.ProtocolError(
                    code="tool_failed", message="secret output", retryable=False
                ),
            )
        ),
        approval="allowed_once",
    )


def test_a_subagents_records_go_to_its_roots_queue() -> None:
    """*Prepare*: A followed root Session and a subagent adopted under it.
    *Do*: The subagent makes a model call, then a tool call of its Turn fails.
    *Assert*: The root's queue holds both, named with the subagent's Session,
        and the failure keeps its code but not its message.
    """
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    observations.follow("root", queue, host_context=lambda: {"message_id": "m-1"})
    observations.adopt("child", "root")

    # Do
    observations.emit(_model_attempt(observations, "child", "turn-1"))
    observations.emit(_failed_tool("turn-1"))

    # Assert
    model, tool = queue.drain()
    assert isinstance(model, ModelAttemptRecord)
    assert (model.session_id, model.turn_id, dict(model.context)) == (
        "child",
        "turn-1",
        {"message_id": "m-1"},
    )
    assert isinstance(tool, ToolOutcomeRecord)
    assert (tool.session_id, tool.outcome, tool.error_code) == (
        "child",
        "failed",
        "tool_failed",
    )
    assert "secret" not in repr(tool)


def test_only_allowlisted_host_context_reaches_the_model_call() -> None:
    """*Prepare*: A root Session whose host context holds more than the allowlist.
    *Do*: Ask the context of one of its model calls.
    *Assert*: It holds the Session and the allowlisted string keys only.
    """
    # Prepare
    observations = TargetObservations()
    observations.follow(
        "root",
        TargetObservationQueue(),
        host_context=lambda: {
            "message_id": "m-1",
            "user_plan": "pro",
            "parent_session_id": "other",
        },
    )

    # Do
    context = observations.context(session_id="root", turn_id="turn-1")

    # Assert
    assert context is not None
    assert context.attributes == {"session_id": "root", "message_id": "m-1"}


def test_a_failing_host_context_leaves_the_call_its_session_only() -> None:
    # Prepare
    def broken() -> dict[str, str]:
        raise RuntimeError("down")

    observations = TargetObservations()
    observations.follow("root", TargetObservationQueue(), host_context=broken)

    # Do
    context = observations.context(session_id="root", turn_id="turn-1")

    # Assert
    assert context is not None
    assert context.attributes == {"session_id": "root"}


def test_a_tool_outcome_is_placed_by_its_turns_start() -> None:
    """*Prepare*: A followed root Session whose Turn started without a model call.
    *Do*: A tool call of that Turn fails.
    *Assert*: The outcome is recorded for the Session, with the host context
        read then.
    """
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    observations.follow("root", queue, host_context=lambda: {"message_id": "m-1"})
    observations.emit(
        AgentOperationStarted(session_id="root", turn_id="turn-1", input=[])
    )

    # Do
    observations.emit(_failed_tool("turn-1"))

    # Assert
    [tool] = queue.drain()
    assert (tool.session_id, dict(tool.context)) == ("root", {"message_id": "m-1"})


def test_a_turn_a_reopened_session_carries_on_records_its_tool_outcomes() -> None:
    """*Prepare*: A followed root Session, reopened with a Turn left running,
        which does not start again.
    *Do*: A tool call of that Turn fails before the Turn is learned, as while
        the reopen carries it on; the reopen then learns it; another fails.
    *Assert*: The early outcome waits without the tool's output. Once the Turn
        is learned, both are recorded for the Session, in order.
    """
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    observations.follow("root", queue, host_context=lambda: {"message_id": "m-1"})

    # Do
    observations.emit(_failed_tool("left-turn", call_id="call-1"))
    held = queue.drain()
    waiting = repr(observations._unplaced)
    observations.remember_turn("root", "left-turn")
    observations.emit(_failed_tool("left-turn", call_id="call-2"))

    # Assert
    assert held == []
    assert "call-1" in waiting
    assert "secret" not in waiting
    records = queue.drain()
    assert [
        (tool.session_id, tool.turn_id, tool.call_id, dict(tool.context))
        for tool in records
        if isinstance(tool, ToolOutcomeRecord)
    ] == [
        ("root", "left-turn", "call-1", {"message_id": "m-1"}),
        ("root", "left-turn", "call-2", {"message_id": "m-1"}),
    ]


def test_a_tool_outcome_waits_for_a_model_call_to_name_its_turn() -> None:
    """*Prepare*: A followed root Session.
    *Do*: A tool call of a Turn not learned yet fails, then a model call of
        that Turn names it.
    *Assert*: The outcome is recorded for the Session.
    """
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    observations.follow("root", queue, host_context=dict)

    # Do
    observations.emit(_failed_tool("turn-1"))
    observations.context(session_id="root", turn_id="turn-1")

    # Assert
    [tool] = queue.drain()
    assert (tool.session_id, tool.turn_id) == ("root", "turn-1")


def test_a_tool_outcome_gets_the_message_its_turns_model_call_could_not() -> None:
    """*Prepare*: A followed root Session whose host context gives no message
        when its Turn's model call reads it, as before its adapter binds.
    *Do*: The host context gives the message, then a tool call of the Turn fails.
    *Assert*: The model attempt has no message; the tool outcome has it.
    """
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    host_context: dict[str, str] = {}
    observations.follow("root", queue, host_context=lambda: host_context)
    observations.emit(_model_attempt(observations, "root", "turn-1"))

    # Do
    host_context["message_id"] = "m-1"
    observations.emit(_failed_tool("turn-1"))

    # Assert
    model, tool = queue.drain()
    assert (dict(model.context), dict(tool.context)) == ({}, {"message_id": "m-1"})


def test_nothing_is_recorded_for_an_unknown_or_forgotten_session() -> None:
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    observations.follow("root", queue, host_context=dict)
    observations.adopt("child", "root")
    observations.forget("root")

    # Do
    contexts = [
        observations.context(session_id=session_id, turn_id="turn-1")
        for session_id in ("root", "child", "stranger")
    ]
    observations.emit(_failed_tool("turn-1"))

    # Assert
    assert contexts == [None, None, None]
    assert queue.drain() == []


def test_a_queue_nobody_drains_keeps_its_latest_records() -> None:
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue(limit=2)
    observations.follow("root", queue, host_context=dict)

    # Do
    for turn in ("turn-1", "turn-2", "turn-3"):
        observations.emit(_model_attempt(observations, "root", turn))

    # Assert
    assert [record.turn_id for record in queue.drain()] == ["turn-2", "turn-3"]
    assert queue.drain() == []


def test_a_failed_attempt_keeps_its_request_and_error_type() -> None:
    """*Prepare*: A followed root Session.
    *Do*: A model attempt starts with its request sizes, its provider call
        sends a reasoning setting, then the attempt fails.
    *Assert*: Its record holds the sizes, the setting, the outcome and the
        error type.
    """
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    observations.follow("root", queue, host_context=dict)
    context = observations.context(session_id="root", turn_id="turn-1")
    assert context is not None

    # Do
    observations.emit(
        ModelAttemptStarted(
            action_id="action-1",
            turn_id="turn-1",
            context=context,
            model="model",
            provider="mistral",
            call_type="main_call",
            context_characters=120,
            context_messages=3,
            prompt_characters=40,
        )
    )
    observations.emit(
        ModelOperationStarted(
            action_id="action-1",
            turn_id="turn-1",
            provider="mistral",
            model="model",
            purpose="agent",
            attempt=1,
            request=AgentCompletionRequest(
                action_id="action-1",
                turn_id="turn-1",
                purpose="agent",
                iteration=0,
                max_iterations=None,
                messages=[],
            ),
            sampling=CompletionSamplingParams(reasoning_level="high"),
        )
    )
    observations.emit(
        ModelAttemptFinished(
            action_id="action-1",
            turn_id="turn-1",
            context=context,
            model="model",
            provider="mistral",
            call_type="main_call",
            outcome="failed",
            duration_seconds=1.0,
            stop_reason="error",
            error_type="completion_timeout",
        )
    )

    # Assert
    [record] = queue.drain()
    assert isinstance(record, ModelAttemptRecord)
    assert (
        record.outcome,
        record.error_type,
        record.context_characters,
        record.context_messages,
        record.prompt_characters,
        record.reasoning_level,
    ) == ("failed", "completion_timeout", 120, 3, 40, "high")


def test_a_session_reopened_meanwhile_is_not_forgotten_by_its_old_queue() -> None:
    """*Prepare*: A root Session followed on one queue, then reopened on another.
    *Do*: The first opening ends and forgets its queue.
    *Assert*: The reopened Session still records on its own queue.
    """
    # Prepare
    observations = TargetObservations()
    old, new = TargetObservationQueue(), TargetObservationQueue()
    observations.follow("root", old, host_context=dict)
    observations.follow("root", new, host_context=dict)

    # Do
    forgotten = observations.forget("root", old)
    observations.emit(_model_attempt(observations, "root", "turn-1"))

    # Assert
    assert not forgotten
    assert len(new.drain()) == 1
    assert old.drain() == []


def test_a_message_id_the_provider_would_refuse_is_left_out() -> None:
    # Prepare
    observations = TargetObservations()
    observations.follow(
        "root", TargetObservationQueue(), host_context=lambda: {"message_id": "m" * 513}
    )

    # Do
    context = observations.context(session_id="root", turn_id="turn-1")

    # Assert
    assert context is not None
    assert context.attributes == {"session_id": "root"}


def test_a_failed_reopen_gives_the_open_session_its_queue_back() -> None:
    """*Prepare*: A root Session open on one queue, being reopened on another,
        which records a model attempt meanwhile.
    *Do*: The reopen fails and undoes its follow.
    *Assert*: The open Session's first queue gets that attempt, and records
        the next ones.
    """
    # Prepare
    observations = TargetObservations()
    open_queue, reopen_queue = TargetObservationQueue(), TargetObservationQueue()
    observations.follow("root", open_queue, host_context=dict)
    undo = observations.follow("root", reopen_queue, host_context=dict)
    observations.emit(_model_attempt(observations, "root", "turn-1"))

    # Do
    undo()
    observations.emit(_model_attempt(observations, "root", "turn-2"))

    # Assert
    assert [record.turn_id for record in open_queue.drain()] == ["turn-1", "turn-2"]
    assert reopen_queue.drain() == []


def test_a_reopen_shut_down_after_open_gives_the_open_session_its_queue_back() -> None:
    """*Prepare*: A root Session open on one queue, reopened on another, which
        records a model attempt.
    *Do*: The reopen shuts down before it is used, while the first open stays.
    *Assert*: The first open records again, with that attempt, and the Session
        is not forgotten.
    """
    # Prepare
    observations = TargetObservations()
    open_queue, reopen_queue = TargetObservationQueue(), TargetObservationQueue()
    observations.follow("root", open_queue, host_context=dict)
    observations.follow("root", reopen_queue, host_context=dict)
    observations.emit(_model_attempt(observations, "root", "turn-1"))

    # Do
    forgotten = observations.forget("root", reopen_queue)
    observations.emit(_model_attempt(observations, "root", "turn-2"))

    # Assert
    assert not forgotten
    assert [record.turn_id for record in open_queue.drain()] == ["turn-1", "turn-2"]


def test_a_turn_a_reopen_ended_records_the_tool_it_abandoned() -> None:
    """*Prepare*: A followed root Session.
    *Do*: The reopen ends a Turn left running, with the outcome of the tool it
        abandons, then learns that Turn.
    *Assert*: The outcome is recorded for the Session, with its message.
    """
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    observations.follow("root", queue, host_context=lambda: {"message_id": "m-1"})

    # Do
    observations.emit(_failed_tool("left-turn"))
    observations.remember_turn("root", "left-turn")

    # Assert
    [tool] = queue.drain()
    assert (tool.session_id, dict(tool.context)) == ("root", {"message_id": "m-1"})


def test_the_latest_live_open_gives_the_sessions_attribution() -> None:
    """*Prepare*: A root Session open, then reopened with its own attribution,
        and a subagent adopted under it.
    *Do*: Read the attribution; the reopen shuts down before it is used; read
        it again.
    *Assert*: The reopen's first, then the first open's again; a subagent has
        none of its own.
    """
    # Prepare
    observations = TargetObservations()
    observations.follow(
        "root",
        TargetObservationQueue(),
        host_context=lambda: {"session_id": "root", "message_id": "m-1"},
    )
    reopen_queue = TargetObservationQueue()
    observations.follow(
        "root",
        reopen_queue,
        host_context=lambda: {"session_id": "root", "message_id": "m-2"},
    )
    observations.adopt("child", "root")

    # Do
    while_reopened = observations.host_context_of("root")
    observations.forget("root", reopen_queue)
    after = observations.host_context_of("root")

    # Assert
    assert while_reopened == {"session_id": "root", "message_id": "m-2"}
    assert after == {"session_id": "root", "message_id": "m-1"}
    assert observations.host_context_of("child") == {}


def test_a_subagents_compaction_waits_for_its_turn_then_goes_to_its_root() -> None:
    """*Prepare*: A followed root Session and a subagent adopted under it.
    *Do*: A compaction of a Turn not learned yet fails; then the Turn starts.
    *Assert*: The root's queue holds the compaction once its Turn names the
        subagent, with its threshold and Vibe's failure reason.
    """
    # Prepare
    observations = TargetObservations()
    queue = TargetObservationQueue()
    observations.follow("root", queue, host_context=lambda: {"message_id": "m-1"})
    observations.adopt("child", "root")

    # Do
    observations.emit(
        ContextCompactionFinished(
            turn_id="turn-1",
            compaction_id="compaction-1",
            attempt=1,
            outcome="failed",
            compaction_threshold=60_000,
            code="invalid_compaction_summary",
            reason="tool_call",
        )
    )
    held = queue.drain()
    observations.emit(
        AgentOperationStarted(session_id="child", turn_id="turn-1", input=[])
    )

    # Assert
    assert held == []
    assert queue.drain() == [
        CompactionRecord(
            session_id="child",
            turn_id="turn-1",
            compaction_id="compaction-1",
            context={"message_id": "m-1"},
            succeeded=False,
            compaction_threshold=60_000,
            reason="tool_call",
        )
    ]
