"""Vibe's public history kept in step with Session API history events."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentResultContextMessageHistoryEntry,
    CheckpointHistoryEntry,
    HistoryEntry,
    HistoryEntryAddedEvent,
    HistoryEntryCompletedEvent,
    HistoryEntryPatchedEvent,
    InputContextMessageHistoryEntry,
    JsonPatchAppendOperation,
    JsonPatchOperation as ApiJsonPatchOperation,
    JsonPatchReplaceOperation,
    MessageHistoryEntry,
    NoticeHistoryEntry,
    TextContentBlock,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
    UnknownHistoryEntry,
)
from vibe.app_server import _session_api_projection
from vibe.app_server._session_api_projection import (
    ApiHistoryProjection,
    EntryChange,
    ReadProjections,
)
from vibe.app_server._unified_history_projection import project_raw_history_entry
from vibe.app_server.models import (
    AnsweredCallbackState,
    PublicAgentResultEntry,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    UserAnswer,
    UserInputCallbackOutput,
    UserQuestionResult,
)
from vibe.core.tools.builtins.skill import skill_content_marker

SESSION_ID = "session-1"
ROOT = Path("/work")
FILE = "/work/src/app.py"

type HistoryEvent = (
    HistoryEntryAddedEvent | HistoryEntryPatchedEvent | HistoryEntryCompletedEvent
)
type Step = tuple[HistoryEvent, HistoryEntry]


def _base(entry_id: str, index: int, *, generating: bool = False) -> dict[str, Any]:
    return {
        "id": entry_id,
        "index": index,
        "turn_id": "turn-1",
        "generation_status": "generating" if generating else "complete",
        "created_at": 10 + index,
        "updated_at": 10 + index,
    }


def _skill_message() -> MessageHistoryEntry:
    body = f"{skill_content_marker('lint')}\n# Skill: lint\n\nDo it.\n</skill_content>"
    return MessageHistoryEntry(
        **_base("user-1", 0),
        role="user",
        content=[TextContentBlock(text="/lint the app"), TextContentBlock(text=body)],
        annotations={
            "vibe.source": "turn_start",
            "vibe.userDisplayContent": {
                "version": "1",
                "host": "vibe",
                "content": [{"type": "vibe.skill_invocation", "name": "lint"}],
            },
        },
    )


def _assistant(text: str, *, generating: bool, updated_at: int) -> MessageHistoryEntry:
    return MessageHistoryEntry(
        **{**_base("assistant-1", 1, generating=generating), "updated_at": updated_at},
        role="assistant",
        content=[TextContentBlock(text=text)],
    )


def _tool_call() -> ToolCallHistoryEntry:
    return ToolCallHistoryEntry(
        **_base("effect-read:call", 2),
        tool_call_id="call-read",
        tool_kind="local",
        name="read_file",
        arguments={"path": FILE},
    )


def _effect_display(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "detail": {
            "kind": "tool",
            "toolName": "read_file",
            "input": {"path": FILE},
            "display": {"summary": "read_file", "statusText": "Reading"},
        },
        "state": state,
        "title": "read_file",
    }


def _running_result(output_text: str, updated_at: int) -> ToolResultHistoryEntry:
    return ToolResultHistoryEntry(
        **{**_base("effect-read:result", 3, generating=True), "updated_at": updated_at},
        tool_call_id="call-read",
        name="read_file",
        result=output_text,
        annotations={
            "vibe.effect": _effect_display({
                "status": "running",
                "outputText": output_text,
            })
        },
    )


def _completed_result() -> ToolResultHistoryEntry:
    return ToolResultHistoryEntry(
        **{**_base("effect-read:result", 3), "updated_at": 30},
        tool_call_id="call-read",
        name="read_file",
        result={
            "structured_content": {
                "path": FILE,
                "content": "print('hi')\n",
                "offset": 0,
                "lines_read": 1,
            }
        },
        annotations={
            "vibe.effect": _effect_display({
                "status": "completed",
                "outputText": "print('hi')\n",
                "display": {"success": True, "message": "1 line"},
            })
        },
    )


def _checkpoint() -> CheckpointHistoryEntry:
    return CheckpointHistoryEntry(
        **_base("checkpoint-1", 4),
        checkpoint_kind="custom",
        message="Rewound",
        annotations={"vibe.checkpointKind": "rewind"},
    )


def _notices() -> list[NoticeHistoryEntry]:
    return [
        NoticeHistoryEntry(
            **_base("notice-1", 5),
            level="info",
            message="Agent changed",
            details={"kind": "agent_changed", "agentName": "plan"},
        ),
        NoticeHistoryEntry(
            **_base("notice-2", 6),
            level="info",
            message="Loop fired",
            details={"kind": "scheduled_loop_fired", "loopId": "loop-1"},
            annotations={"vibe.noticeDetailsKey": "details"},
        ),
    ]


def _patched(after: HistoryEntry, patches: Sequence[ApiJsonPatchOperation]) -> Step:
    event = HistoryEntryPatchedEvent(
        entry_id=after.id, entry_index=after.index, patches=list(patches)
    )
    return event, after


def _steps() -> list[Step]:
    """A Turn as the Session API streams it: each event, then the entry it leaves."""
    message = _skill_message()
    started = _assistant("", generating=True, updated_at=11)
    streamed = _assistant("Hi", generating=True, updated_at=12)
    answered = _assistant("Hi!", generating=True, updated_at=13)
    finished = _assistant("Hi!", generating=False, updated_at=14)
    running = _running_result("", 13)
    output = _running_result("print(", 20)
    return [
        (HistoryEntryAddedEvent(entry=message), message),
        (HistoryEntryAddedEvent(entry=started), started),
        _patched(
            streamed,
            [
                JsonPatchAppendOperation(path="/content/0/text", value="Hi"),
                JsonPatchReplaceOperation(path="/updatedAt", value=12),
            ],
        ),
        _patched(
            answered,
            [
                JsonPatchAppendOperation(path="/content/0/text", value="!"),
                JsonPatchReplaceOperation(path="/updatedAt", value=13),
            ],
        ),
        (HistoryEntryCompletedEvent(entry=finished), finished),
        (HistoryEntryAddedEvent(entry=_tool_call()), _tool_call()),
        (HistoryEntryAddedEvent(entry=running), running),
        _patched(
            output,
            [
                JsonPatchAppendOperation(path="/result", value="print("),
                JsonPatchAppendOperation(
                    path="/annotations/vibe.effect/state/outputText", value="print("
                ),
                JsonPatchReplaceOperation(path="/updatedAt", value=20),
            ],
        ),
        (HistoryEntryCompletedEvent(entry=_completed_result()), _completed_result()),
        (HistoryEntryAddedEvent(entry=_checkpoint()), _checkpoint()),
        *((HistoryEntryAddedEvent(entry=notice), notice) for notice in _notices()),
    ]


def _entries(steps: Sequence[Step]) -> list[HistoryEntry]:
    entries: dict[str, HistoryEntry] = {}
    for _event, entry in steps:
        entries[entry.id] = entry
    return list(entries.values())


def _has_call_without_result(entries: Sequence[HistoryEntry]) -> bool:
    results = {
        entry.tool_call_id
        for entry in entries
        if isinstance(entry, ToolResultHistoryEntry)
    }
    return any(
        isinstance(entry, ToolCallHistoryEntry) and entry.tool_call_id not in results
        for entry in entries
    )


def _projected_at_once(
    entries: Sequence[HistoryEntry], display_roots: Sequence[Path] = (ROOT,)
) -> list[PublicHistoryEntry]:
    """Each entry's runtime-format record projected as the adapter does, at once.

    Messages come without a source: ``test_message_source.py`` covers it, so
    compare them with ``_without_sources``.
    """
    ordered = sorted(entries, key=lambda entry: entry.index)
    results = {
        entry.tool_call_id: entry
        for entry in ordered
        if isinstance(entry, ToolResultHistoryEntry)
    }
    history: list[PublicHistoryEntry] = []
    for entry in ordered:
        if isinstance(entry, ToolResultHistoryEntry) or (
            isinstance(entry, ToolCallHistoryEntry)
            and entry.tool_call_id not in results
        ):
            continue
        result = (
            results.get(entry.tool_call_id)
            if isinstance(entry, ToolCallHistoryEntry)
            else None
        )
        raw = _session_api_projection._raw_entry(entry, SESSION_ID, result, None)
        if raw is not None:
            history.extend(project_raw_history_entry(raw, tuple(display_roots)))
    return _without_sources(history)


def _without_sources(history: Sequence[PublicHistoryEntry]) -> list[PublicHistoryEntry]:
    return [
        entry.model_copy(update={"source": None})
        if isinstance(entry, PublicMessageEntry)
        else entry
        for entry in history
    ]


def _projection(entries: Sequence[HistoryEntry] = ()) -> ApiHistoryProjection:
    projection = ApiHistoryProjection(SESSION_ID, [ROOT])
    projection.reset(entries)
    return projection


def _raw_ids(changes: Sequence[EntryChange]) -> list[object]:
    return [change.raw["id"] if change.raw else None for change in changes]


def _public(projection: ApiHistoryProjection, entry_id: str) -> dict[str, Any]:
    entry = next(entry for entry in projection.history if entry.id == entry_id)
    return entry.model_dump(mode="json", by_alias=True)


def test_reset_gives_the_history_a_read_projects() -> None:
    """*Prepare*: A Turn with a skill invocation, a streamed answer, a tool
        call and its result, a checkpoint and two notices.
    *Do*: Reset a projection from those Session API entries.
    *Assert*: The public history equals every entry projected at once, as a
        read gives it, and covers every kind of entry.
    """
    # Prepare
    entries = _entries(_steps())

    # Do
    history = ApiHistoryProjection(SESSION_ID, [ROOT]).reset(entries)

    # Assert
    assert _without_sources(history) == _projected_at_once(entries)
    assert [entry.id for entry in history] == [
        "user-1",
        "user-1:invoked-skill:lint",
        "assistant-1",
        "effect-read",
        "checkpoint-1",
        "notice-1",
        "notice-2",
    ]


def test_events_applied_one_by_one_give_the_same_history_as_a_reset() -> None:
    """*Prepare*: An empty projection and the Turn's events.
    *Do*: Apply the events one at a time.
    *Assert*: After every event, the history equals a reset from the entries
        so far, and the same entries projected at once whenever they can be:
        that projection fails on a tool call whose result is not there yet.
    """
    # Prepare
    steps = _steps()
    projection = _projection()

    for count, (event, _entry) in enumerate(steps, start=1):
        # Do
        projection.apply(event)

        # Assert
        entries = _entries(steps[:count])
        assert projection.history == _projection(entries).history
        if not _has_call_without_result(entries):
            assert _without_sources(projection.history) == _projected_at_once(entries)


def test_a_tool_call_shows_once_its_result_arrives() -> None:
    """*Prepare*: A projection holding the user message.
    *Do*: Apply the tool call, then its first result.
    *Assert*: The call alone changes nothing; the result adds the effect,
        reported with the call's runtime-format record.
    """
    # Prepare
    projection = _projection([_skill_message()])

    # Do
    on_call = projection.apply(HistoryEntryAddedEvent(entry=_tool_call()))
    on_result = projection.apply(HistoryEntryAddedEvent(entry=_running_result("", 13)))

    # Assert
    assert on_call == []
    assert _raw_ids(on_result) == ["effect-read"]
    assert projection.history[-1].id == "effect-read"


@pytest.mark.parametrize(
    ("step", "entry_id", "path", "value"),
    [
        pytest.param(3, "assistant-1", ("content", 0, "text"), "Hi!", id="text"),
        pytest.param(7, "effect-read", ("state", "outputText"), "print(", id="tool"),
    ],
)
def test_a_streamed_patch_changes_only_its_entry(
    step: int, entry_id: str, path: tuple[str | int, ...], value: str
) -> None:
    """*Prepare*: A projection holding the Turn up to one streamed patch.
    *Do*: Apply that patch.
    *Assert*: Only the patched entry is reported, and the history shows the
        streamed text.
    """
    # Prepare
    steps = _steps()
    projection = _projection(_entries(steps[:step]))

    # Do
    changes = projection.apply(steps[step][0])

    # Assert
    assert _raw_ids(changes) == [entry_id]
    shown: Any = _public(projection, entry_id)
    for key in path:
        shown = shown[key]
    assert shown == value


def test_a_tool_result_changes_only_the_effect_it_settles() -> None:
    """*Prepare*: A projection holding the whole Turn with the tool running.
    *Do*: Apply the result's completion.
    *Assert*: Only the tool's effect changed, from running to completed, with
        its path shown relative to the workspace.
    """
    # Prepare
    steps = _steps()
    projection = _projection(_entries([*steps[:8], *steps[9:]]))
    assert _public(projection, "effect-read")["state"]["status"] == "running"

    # Do
    changes = projection.apply(steps[8][0])

    # Assert
    assert _raw_ids(changes) == ["effect-read"]
    state = _public(projection, "effect-read")["state"]
    assert state["status"] == "completed"
    assert state["display"]["message"] == "1 line from src/app.py"


def test_a_tool_result_with_a_status_a_newer_host_added_shows_completed() -> None:
    """*Prepare*: A tool call and its result, whose generation status is one
        this reader does not know.
    *Do*: Project the call with its result.
    *Assert*: The effect is completed, as a message with that status is.
    """
    # Prepare
    result = ToolResultHistoryEntry.model_validate({
        **_completed_result().model_dump(by_alias=True),
        "generationStatus": "archived",
    })
    message = MessageHistoryEntry.model_validate({
        **_skill_message().model_dump(by_alias=True),
        "generationStatus": "archived",
    })

    # Do
    effect = _session_api_projection._raw_entry(_tool_call(), SESSION_ID, result, None)
    shown = _session_api_projection._raw_entry(message, SESSION_ID, None, None)

    # Assert
    assert str(result.generation_status) == "archived"
    assert effect is not None and shown is not None
    assert effect["generationStatus"] == shown["generationStatus"] == "completed"


def test_a_skill_invocation_adds_its_message_and_skill_effect() -> None:
    """*Prepare*: An empty projection.
    *Do*: Apply the user message that invokes the lint skill.
    *Assert*: Two public entries are added from the one message record: the
        message and the skill effect.
    """
    # Prepare
    projection = _projection()

    # Do
    changes = projection.apply(HistoryEntryAddedEvent(entry=_skill_message()))

    # Assert
    assert _raw_ids(changes) == ["user-1", "user-1"]
    assert [entry.id for entry in projection.history] == [
        "user-1",
        "user-1:invoked-skill:lint",
    ]


def test_an_unchanged_entry_reports_no_change_and_keeps_its_object() -> None:
    """*Prepare*: A projection holding the Turn.
    *Do*: Apply a completion that repeats a notice as it already is.
    *Assert*: Nothing changed, and the history keeps the same entry object.
    """
    # Prepare
    entries = _entries(_steps())
    projection = _projection(entries)
    before = projection.history[-1]

    # Do
    changes = projection.apply(HistoryEntryCompletedEvent(entry=_notices()[1]))

    # Assert
    assert changes == []
    assert projection.history[-1] is before


def test_a_patch_for_an_entry_outside_the_page_changes_nothing() -> None:
    """*Prepare*: A projection reset from a page without the answer.
    *Do*: Apply a patch to the answer.
    *Assert*: Nothing changed and the history is unchanged.
    """
    # Prepare
    projection = _projection([_skill_message()])
    before = projection.history

    # Do
    changes = projection.apply(_steps()[3][0])

    # Assert
    assert changes == []
    assert projection.history == before


_QUESTION_REQUEST: Any = {
    "questions": [
        {"question": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]}
    ]
}
_QUESTION_ANSWER = UserInputCallbackOutput(
    result=UserQuestionResult(answers=[UserAnswer(question="Ship it?", answer="Yes")])
)


def _question_call() -> ToolCallHistoryEntry:
    return ToolCallHistoryEntry(
        **_base("effect-question:call", 0),
        tool_call_id="question-1",
        tool_kind="client",
        name="ui.ask_user_question",
        arguments=_QUESTION_REQUEST,
    )


def _question_result() -> ToolResultHistoryEntry:
    return ToolResultHistoryEntry(
        **_base("effect-question:result", 1),
        tool_call_id="question-1",
        name="ui.ask_user_question",
        result={
            "structured_content": _QUESTION_ANSWER.result.model_dump(
                mode="json", by_alias=True
            )
        },
        annotations={
            "vibe.effect": cast(
                Any,
                {
                    "detail": {
                        "kind": "tool",
                        "toolName": "ui.ask_user_question",
                        "input": _QUESTION_REQUEST,
                        "display": {"summary": "Asking", "statusText": "Asking"},
                    },
                    "state": {
                        "status": "completed",
                        "display": {"success": True, "message": "Answered"},
                    },
                    "title": "Asking",
                },
            )
        },
    )


def test_a_settled_question_in_history_shows_as_its_callback() -> None:
    """*Prepare*: A question to the user as history keeps it: the
        ``ui.ask_user_question`` call and its result.
    *Do*: Reset a projection from them.
    *Assert*: After the call's effect, the public history holds the answered
        callback under the ID the client was asked by, with its request and
        answer, as a resumed Session shows it.
    """
    # Prepare
    entries: list[HistoryEntry] = [_question_call(), _question_result()]

    # Do
    history = _projection(entries).history

    # Assert
    callback = history[-1]
    assert [entry.id for entry in history] == [
        "effect-question",
        "user-input-turn-1-question-1",
    ]
    assert isinstance(callback, PublicCallbackEntry)
    assert callback.callback_id == "user-input-turn-1-question-1"
    assert callback.related_entry_id == "effect-question"
    assert callback.generation_status is PublicEntryGenerationStatus.COMPLETED
    assert callback.state == AnsweredCallbackState(output=_QUESTION_ANSWER)


def test_questions_of_two_turns_under_one_reused_call_id_keep_their_own_ids() -> None:
    """*Prepare*: Two Turns whose provider named both questions' calls
        ``question-1``, as one that restarts its tool call IDs every reply
        does, each with its answer.
    *Do*: Reset a projection from them.
    *Assert*: Each question shows as its own settled callback, under an ID
        that names its Turn.
    """
    # Prepare
    second = {"turn_id": "turn-2"}
    entries: list[HistoryEntry] = [
        _question_call(),
        _question_result(),
        _question_call().model_copy(
            update={**second, "id": "effect-question-2:call", "index": 2}
        ),
        _question_result().model_copy(
            update={**second, "id": "effect-question-2:result", "index": 3}
        ),
    ]

    # Do
    history = _projection(entries).history

    # Assert
    assert [
        (entry.id, entry.turn_id, entry.related_entry_id)
        for entry in history
        if isinstance(entry, PublicCallbackEntry)
    ] == [
        ("user-input-turn-1-question-1", "turn-1", "effect-question"),
        ("user-input-turn-2-question-1", "turn-2", "effect-question-2"),
    ]


def test_a_question_an_earlier_build_kept_in_history_is_shown_once() -> None:
    """*Prepare*: A question's call and result, and the callback entry an
        earlier build kept for it, an entry of the unknown type ``callback``.
    *Do*: Reset a projection from them.
    *Assert*: Only the callback the call gives shows.
    """
    # Prepare
    kept = UnknownHistoryEntry.model_validate({
        **_base("user-input-1", 2),
        "type": "callback",
        "callbackId": "user-input-1",
        "title": "User input required",
        "detail": {"kind": "user_input", "request": _QUESTION_REQUEST},
        "state": {
            "status": "answered",
            "output": _QUESTION_ANSWER.model_dump(mode="json", by_alias=True),
        },
    })

    # Do
    history = _projection([_question_call(), _question_result(), kept]).history

    # Assert
    assert [
        entry.id for entry in history if isinstance(entry, PublicCallbackEntry)
    ] == ["user-input-turn-1-question-1"]


def test_a_resolved_question_shows_before_its_result() -> None:
    """*Prepare*: A projection holding a question's call, without its result.
    *Do*: Settle the question with the callback its resolution gave.
    *Assert*: The settled callback shows at once, as the resolution gave it.
    """
    # Prepare
    projection = _projection([_question_call()])
    settled = {
        "type": "callback",
        "id": "user-input-turn-1-question-1",
        "callbackId": "user-input-turn-1-question-1",
        "sessionId": SESSION_ID,
        "turnId": "turn-1",
        "createdAt": 10,
        "updatedAt": 20,
        "generationStatus": "completed",
        "relatedEntryId": "effect-question",
        "inputEntryId": None,
        "title": "User input required",
        "detail": {"kind": "user_input", "request": _QUESTION_REQUEST},
        "state": {
            "status": "answered",
            "output": _QUESTION_ANSWER.model_dump(mode="json", by_alias=True),
        },
    }

    # Do
    changes = projection.settle_question("turn-1", "question-1", settled)

    # Assert
    [callback] = projection.history
    assert [change.entry.id for change in changes] == ["user-input-turn-1-question-1"]
    assert isinstance(callback, PublicCallbackEntry)
    assert callback.updated_at == 20
    assert callback.state == AnsweredCallbackState(output=_QUESTION_ANSWER)


CHILD_UUID = "0193f1a2-0000-7000-8000-000000000001"


def _target_result(termination: dict[str, Any]) -> HistoryEntry:
    return AgentResultContextMessageHistoryEntry.model_validate({
        **_base("result-1", 0),
        "type": "message",
        "role": "context",
        "kind": "result",
        "message_id": "0193f1a2-0000-7000-8000-000000000002",
        "source": {"type": "agent", "session_id": CHILD_UUID, "agent_path": "/root/qa"},
        "recipient": {
            "session_id": "0193f1a2-0000-7000-8000-000000000003",
            "agent_path": "/root",
        },
        "source_turn_id": "child-turn-2",
        "termination": termination,
    })


@pytest.mark.parametrize(
    ("termination", "outcome", "message", "output"),
    [
        (
            {
                "outcome": "failed",
                "error": {"message": "Timed out (ReadTimeout).", "retryable": True},
            },
            "failed",
            "Timed out (ReadTimeout).",
            None,
        ),
        (
            {"outcome": "cancelled", "reason": "interrupt requested"},
            "cancelled",
            "interrupt requested",
            None,
        ),
        (
            {"outcome": "completed", "output": [{"type": "text", "text": "Done."}]},
            "completed",
            None,
            "Done.",
        ),
    ],
)
def test_a_subagent_result_of_the_target_runtime_shows_as_an_agent_result(
    termination: dict[str, Any], outcome: str, message: str | None, output: str | None
) -> None:
    """*Prepare*: A subagent's result as the target runtime records it in its
        parent's history: a context message of kind ``result``.
    *Do*: Reset a projection from it.
    *Assert*: The public history holds one agent result naming the subagent,
        its Session, the outcome, and the error, reason or answer.
    """
    # Prepare
    entry = _target_result(termination)

    # Do
    [result] = _projection([entry]).history

    # Assert
    assert result == PublicAgentResultEntry(
        id="result-1",
        session_id=SESSION_ID,
        turn_id="turn-1",
        created_at=10,
        updated_at=10,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        agent_path="/root/qa",
        child_session_id=CHILD_UUID,
        outcome=outcome,  # type: ignore[arg-type]
        message=message,
        output=output,
    )


def test_a_subagent_result_with_an_outcome_added_later_shows_nothing() -> None:
    """*Prepare*: A target runtime result whose outcome this build does not know.
    *Do*: Reset a projection from it.
    *Assert*: The public history is empty.
    """
    entry = _target_result({"outcome": "paused"})

    assert _projection([entry]).history == []


def test_a_local_subagent_result_shows_as_an_agent_result() -> None:
    """*Prepare*: A subagent's failure as the local runtime's Session API
        carries it: an entry of an unknown type, ``agent_result``.
    *Do*: Reset a projection from it.
    *Assert*: The public history holds the same agent result.
    """
    # Prepare
    entry = UnknownHistoryEntry.model_validate({
        **_base("agent-result-1", 0),
        "type": "agent_result",
        "agentPath": "/root/qa",
        "childSessionId": "child-0123",
        "outcome": "failed",
        "message": "boom",
        "output": None,
    })

    # Do
    [result] = _projection([entry]).history

    # Assert
    assert isinstance(result, PublicAgentResultEntry)
    assert (
        result.agent_path,
        result.child_session_id,
        result.outcome,
        result.message,
    ) == ("/root/qa", "child-0123", "failed", "boom")


def test_a_local_subagent_result_with_an_outcome_added_later_shows_nothing() -> None:
    """*Prepare*: A local runtime result whose outcome this build does not know.
    *Do*: Reset a projection from it.
    *Assert*: The public history is empty instead of the read failing.
    """
    entry = UnknownHistoryEntry.model_validate({
        **_base("agent-result-1", 0),
        "type": "agent_result",
        "agentPath": "/root/qa",
        "childSessionId": "child-0123",
        "outcome": "paused",
        "message": None,
        "output": None,
    })

    assert _projection([entry]).history == []


@pytest.mark.parametrize(
    ("turn_id", "details", "message", "expected"),
    [
        pytest.param(
            None, None, "Compacting context", {"trigger": "manual"}, id="running"
        ),
        pytest.param(
            "turn-1",
            {"outcome": "compacted"},
            "Context compacted",
            {"trigger": "automatic", "outcome": "compacted"},
            id="compacted",
        ),
        pytest.param(
            "turn-1",
            {"outcome": "failed", "code": "provider_error"},
            "Context compaction failed",
            {
                "trigger": "automatic",
                "error": {"code": "provider_error"},
                "outcome": "failed",
                "code": "provider_error",
            },
            id="failed",
        ),
        pytest.param(
            "turn-1",
            {"outcome": "cancelled"},
            "Context compaction interrupted",
            {
                "trigger": "automatic",
                "error": {"code": "interrupted"},
                "outcome": "cancelled",
            },
            id="cancelled",
        ),
    ],
)
def test_a_target_compaction_shows_as_a_local_one(
    turn_id: str | None,
    details: dict[str, Any] | None,
    message: str,
    expected: dict[str, Any],
) -> None:
    """*Prepare*: A compaction checkpoint as the target runtime records it,
        with the summary or the error as its message.
    *Do*: Reset a projection from it.
    *Assert*: It has the local runtime's text, its trigger (manual between
        Turns, automatic within one) and, when it did not compact, an error.
    """
    entry = CheckpointHistoryEntry(
        **{**_base("compaction-1", 0), "turn_id": turn_id},
        checkpoint_kind="compaction",
        message="The whole summary.",
        details=details,
    )

    public = _public(_projection([entry]), "compaction-1")

    assert (public["message"], public["details"]) == (message, expected)


def test_moved_display_roots_reproject_the_paths_they_show() -> None:
    """*Prepare*: A projection holding the Turn, with paths shown under /work.
    *Do*: Move the display roots to /work/src.
    *Assert*: Only the tool's effect changed, and the history equals the
        entries projected at once under the new roots.
    """
    # Prepare
    entries = _entries(_steps())
    projection = _projection(entries)
    moved = [ROOT / "src"]

    # Do
    changes = projection.set_display_roots(moved)

    # Assert
    assert _raw_ids(changes) == ["effect-read"]
    assert _without_sources(projection.history) == _projected_at_once(entries, moved)


@pytest.mark.parametrize("answered", [False, True])
def test_moved_display_roots_keep_a_settled_question(answered: bool) -> None:
    """*Prepare*: A projection holding a settled question, from its resolution
        alone or from its result.
    *Do*: Move the display roots.
    *Assert*: The settled callback still shows.
    """
    # Prepare
    entries = [_question_call(), _question_result()] if answered else [_question_call()]
    projection = _projection(entries)
    if not answered:
        projection.settle_question(
            "turn-1",
            "question-1",
            {
                "type": "callback",
                "id": "user-input-turn-1-question-1",
                "callbackId": "user-input-turn-1-question-1",
                "sessionId": SESSION_ID,
                "turnId": "turn-1",
                "createdAt": 10,
                "updatedAt": 20,
                "generationStatus": "completed",
                "relatedEntryId": "effect-question",
                "inputEntryId": None,
                "title": "User input required",
                "detail": {"kind": "user_input", "request": _QUESTION_REQUEST},
                "state": {
                    "status": "answered",
                    "output": _QUESTION_ANSWER.model_dump(mode="json", by_alias=True),
                },
            },
        )

    # Do
    projection.set_display_roots([ROOT / "src"])

    # Assert
    assert [
        entry.id
        for entry in projection.history
        if isinstance(entry, PublicCallbackEntry)
    ] == ["user-input-turn-1-question-1"]


def test_a_change_mid_history_splices_it_and_reports_the_unchanged_prefix() -> None:
    """*Prepare*: A projection holding the Turn without the tool's result, so
        the call shows nothing yet, with entries after it; its history taken.
    *Do*: Apply the result, then take the history twice.
    *Assert*: The effect is spliced in where the call is; the first take says
        the entries before it are the objects the previous take returned, and
        the second take, with no event between, says all of them are.
    """
    # Prepare
    entries = [
        entry
        for entry in _entries(_steps())
        if not isinstance(entry, ToolResultHistoryEntry)
    ]
    projection = _projection(entries)
    before, unchanged_before = projection.take_history()

    # Do
    projection.apply(HistoryEntryCompletedEvent(entry=_completed_result()))
    after, unchanged = projection.take_history()
    again, unchanged_again = projection.take_history()

    # Assert
    assert unchanged_before == 0
    assert _without_sources(after) == _projected_at_once([
        *entries,
        _completed_result(),
    ])
    position = [entry.id for entry in after].index("effect-read")
    assert unchanged == position
    assert all(old is new for old, new in zip(before[:position], after, strict=False))
    assert after[position + 1 :] == before[position:]
    assert (again, unchanged_again) == (after, len(after))


class _RecordingApps:
    """``SessionMcpApps`` stand-in that records what it was asked to link."""

    def __init__(self) -> None:
        self.linked: list[list[str]] = []

    def apply(self, history: Sequence[PublicHistoryEntry]) -> list[PublicHistoryEntry]:
        self.linked.append([entry.id for entry in history])
        return [entry.model_copy() for entry in history]


def test_a_live_update_links_only_the_entries_that_changed() -> None:
    """*Prepare*: A Session API path over a projection holding the Turn
        without the tool's result, linked once.
    *Do*: Apply the result and link again; then link a new projection.
    *Assert*: The second link passes only the effect and what follows it to
        the MCP apps and keeps the earlier linked copies; a new projection is
        linked whole.
    """
    # Prepare
    from types import SimpleNamespace

    from vibe.app_server._session_api_path import SessionApiPath
    from vibe.app_server._session_api_session import ApiSessionState
    from vibe.app_server.models import (
        IdleSessionStatus,
        PublicSession,
        PublicSessionState,
    )

    apps = _RecordingApps()
    path = SessionApiPath(
        cast(Any, SimpleNamespace(_mcp_apps=apps, _plugin_owners=_RecordingApps())),
        cast(Any, SimpleNamespace(approvals=None)),
    )
    entries = [
        entry
        for entry in _entries(_steps())
        if not isinstance(entry, ToolResultHistoryEntry)
    ]
    state = ApiSessionState(SESSION_ID, [ROOT])
    state.history_projection.reset(entries)
    client = PublicSessionState(
        event_id=0,
        session=PublicSession(
            id=SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
        ),
    )
    first = path._linked_history(state, client)

    # Do
    state.history_projection.apply(
        HistoryEntryCompletedEvent(entry=_completed_result())
    )
    second = path._linked_history(state, client)
    other = ApiSessionState(SESSION_ID, [ROOT])
    other.history_projection.reset(entries)
    path._linked_history(other, client)

    # Assert
    ids = [entry.id for entry in second]
    position = ids.index("effect-read")
    assert apps.linked[1] == ids[position:]
    assert all(old is new for old, new in zip(first[:position], second, strict=False))
    assert apps.linked[2] == [entry.id for entry in first]


def _client_state(history: list[PublicHistoryEntry]) -> Any:
    """The state a client holds, with ``history``."""
    from vibe.app_server.models import (
        IdleSessionStatus,
        PublicSession,
        PublicSessionState,
    )

    return PublicSessionState(
        event_id=0,
        session=PublicSession(
            id=SESSION_ID, status=IdleSessionStatus(), created_at=1, updated_at=1
        ),
        history=history,
    )


def _settled_question_path() -> tuple[
    Any, Any, PublicCallbackEntry, PublicCallbackEntry
]:
    """A Session API path, a state whose projection holds a settled question,
    the projection's copy of it, and a client copy that differs in its time.
    """
    from types import SimpleNamespace

    from vibe.app_server._session_api_path import SessionApiPath
    from vibe.app_server._session_api_session import ApiSessionState

    state = ApiSessionState(SESSION_ID, [ROOT])
    projected = state.history_projection.reset([_question_call(), _question_result()])[
        -1
    ]
    assert isinstance(projected, PublicCallbackEntry)
    kept = projected.model_copy(update={"created_at": 1})
    path = SessionApiPath(
        cast(
            Any,
            SimpleNamespace(
                _mcp_apps=_RecordingApps(), _plugin_owners=_RecordingApps()
            ),
        ),
        cast(Any, SimpleNamespace(approvals=None)),
    )
    return path, state, projected, kept


def test_a_live_update_keeps_the_client_copy_of_a_settled_callback() -> None:
    """*Prepare*: A Session API path over a projection that holds a settled
        question, and a client that already holds its own settled copy.
    *Do*: Link the history twice, the second time with nothing changed.
    *Assert*: Both links hold the client's copy, so the next update shares it
        with the client instead of comparing the rest of the history again.
    """
    # Prepare
    path, state, _projected, kept = _settled_question_path()
    client = _client_state([kept])

    # Do
    first = path._linked_history(state, client)
    second = path._linked_history(state, client)

    # Assert
    assert first[-1] is kept
    assert second[-1] is kept


def test_a_resolution_after_its_entry_links_the_client_copy_next_time() -> None:
    """*Prepare*: A Session API path that linked a settled question while the
        client still held the question open.
    *Do*: The resolution reaches the client with its own copy; link again with
        nothing changed in the projection.
    *Assert*: The first link holds the projection's copy, the second the
        client's, so later updates share it with the client.
    """
    # Prepare
    path, state, projected, kept = _settled_question_path()
    open_client = _client_state([
        kept.model_copy(
            update={"generation_status": PublicEntryGenerationStatus.IN_PROGRESS}
        )
    ])
    first = path._linked_history(state, open_client)

    # Do
    path._question_resolved = True
    second = path._linked_history(state, _client_state([kept]))

    # Assert
    assert first[-1] == projected
    assert first[-1] is not kept
    assert second[-1] is kept


@pytest.mark.parametrize(
    ("role", "marked", "shown"),
    [
        pytest.param("user", True, False, id="user, marked"),
        pytest.param("user", False, True, id="user, marked false"),
        pytest.param("assistant", True, True, id="assistant, marked"),
    ],
)
def test_only_a_user_message_the_host_sent_is_hidden(
    role: Literal["user", "assistant"], marked: bool, shown: bool
) -> None:
    # Prepare
    message = MessageHistoryEntry(
        **_base("message-1", 0),
        role=role,
        content=[TextContentBlock(text="retry", meta={"vibe.injected": marked})],
    )

    # Do
    raw = _session_api_projection._raw_entry(message, SESSION_ID, None, None)

    # Assert
    assert (raw is not None) is shown


_SUBSCRIPTION_DISPLAY = {
    "version": "1",
    "host": "vibe",
    "content": [
        {
            "type": "vibe.subscription_event",
            "externalKey": "github.com/o/r/pull/1",
            "eventKind": "pull_request.check_failed",
        }
    ],
}


@pytest.mark.parametrize("with_display", [True, False], ids=["display", "none"])
def test_context_that_starts_a_turn_shows_only_with_display_content(
    with_display: bool,
) -> None:
    context = InputContextMessageHistoryEntry(
        **_base("context-turn-1", 0),
        content=[TextContentBlock(text="CI failed: lint")],
        annotations=(
            {"vibe.userDisplayContent": _SUBSCRIPTION_DISPLAY} if with_display else {}
        ),
    )

    history = _projected_at_once([context])

    if not with_display:
        assert history == []
        return
    [message] = history
    assert isinstance(message, PublicMessageEntry)
    assert message.role == "user"
    assert message.text == "CI failed: lint"
    assert message.user_display_content is not None
    assert (
        message.user_display_content.model_dump(mode="json", by_alias=True)["content"]
        == _SUBSCRIPTION_DISPLAY["content"]
    )


def _reset(
    entries: Sequence[HistoryEntry],
    *,
    roots: Sequence[Path] = (ROOT,),
    kept: ReadProjections | None = None,
) -> list[PublicHistoryEntry]:
    projection = ApiHistoryProjection(SESSION_ID, roots, read_projections=kept)
    return projection.reset(entries)


@pytest.mark.parametrize(
    ("before", "after", "roots_after"),
    [
        pytest.param(
            [_tool_call()],
            [_tool_call(), _completed_result()],
            (ROOT,),
            id="result-lands",
        ),
        pytest.param(
            [_tool_call(), _running_result("partial", 20)],
            [_tool_call(), _completed_result()],
            (ROOT,),
            id="result-completes",
        ),
        pytest.param(
            [_assistant("draft", generating=True, updated_at=11)],
            [_assistant("draft and more", generating=False, updated_at=12)],
            (ROOT,),
            id="entry-changes",
        ),
        pytest.param(
            [_tool_call(), _completed_result()],
            [_tool_call(), _completed_result()],
            (Path("/work/src"),),
            id="roots-move",
        ),
    ],
)
def test_a_reset_projects_again_what_changed_since_the_last_one(
    before: list[HistoryEntry], after: list[HistoryEntry], roots_after: tuple[Path, ...]
) -> None:
    """*Prepare*: Kept projections from a reset of ``before``.
    *Do*: Reset ``after`` with them.
    *Assert*: The history equals a reset of ``after`` that keeps nothing.
    """
    # Prepare
    kept = ReadProjections()
    _reset(before, kept=kept)

    # Do
    history = _reset(after, roots=roots_after, kept=kept)

    # Assert
    assert history == _reset(after, roots=roots_after)


def test_a_reset_reuses_the_entries_of_unchanged_records() -> None:
    """*Prepare*: Kept projections from a reset of a settled tool call.
    *Do*: Reset the same entries again with them.
    *Assert*: The second reset returns the same public entry objects.
    """
    # Prepare
    kept = ReadProjections()
    entries = [_skill_message(), _tool_call(), _completed_result()]
    first = _reset(entries, kept=kept)

    # Do
    second = _reset(entries, kept=kept)

    # Assert
    assert [id(entry) for entry in second] == [id(entry) for entry in first]


def test_projection_drops_raw_dicts_after_reset_and_rebuilds_raw_entries_on_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A projection reset with settled entries and a ``ReadProjections`` cache.
    *Do*: Inspect retained slot state, read ``raw_entries``, and reset the same entries again.
    *Assert*: Neither ``_slots`` nor ``ReadProjections`` retains raw JSON dicts,
        ``raw_entries`` still produces the runtime records on demand, and the second
        reset reuses cached entries without rebuilding raw dicts.
    """
    # Prepare
    kept = ReadProjections()
    entries = [_skill_message(), _tool_call(), _completed_result()]
    projection = ApiHistoryProjection(SESSION_ID, (ROOT,), read_projections=kept)
    first = projection.reset(entries)

    # Do / Assert: no retained raw dicts in _slots
    assert all(isinstance(slot, list) for slot in projection._slots.values())
    raw_entries = projection.raw_entries
    assert [entry["type"] for entry in raw_entries] == ["message", "effect"]

    # Do / Assert: second reset hits ReadProjections without rebuilding raw dicts
    raw_calls = 0
    original_raw_entry = _session_api_projection._raw_entry

    def counting_raw_entry(*args: Any, **kwargs: Any) -> Any:
        nonlocal raw_calls
        raw_calls += 1
        return original_raw_entry(*args, **kwargs)

    monkeypatch.setattr(_session_api_projection, "_raw_entry", counting_raw_entry)
    second = _reset(entries, kept=kept)

    assert raw_calls == 0
    assert [id(entry) for entry in second] == [id(entry) for entry in first]


def test_read_projections_invalidate_on_source_session_or_question_change() -> None:
    """*Prepare*: A shared ``ReadProjections`` seeded from an initial reset.
    *Do*: Reset again with (1) an earlier opener changing a user message's source while
        the message entry itself is unchanged, (2) a different ``session_id``, and
        (3) a ``USER_QUESTION`` tool call whose result completes.
    *Assert*: Every reset matches a fresh uncached reset with no stale reuse.
    """
    # Prepare
    kept = ReadProjections()
    later_user = MessageHistoryEntry(
        **_base("user-2", 2), role="user", content=[TextContentBlock(text="follow-up")]
    )
    earlier_user = MessageHistoryEntry(
        **_base("user-1", 0), role="user", content=[TextContentBlock(text="first")]
    )
    question_call = ToolCallHistoryEntry(
        **_base("q-1:call", 4),
        tool_call_id="call-q1",
        tool_kind="local",
        name=_session_api_projection.USER_QUESTION,
        arguments={
            "questions": [
                {"question": "Pick", "options": [{"label": "A"}, {"label": "B"}]}
            ]
        },
    )
    question_running = ToolResultHistoryEntry(
        **{**_base("q-1:result", 5, generating=True), "updated_at": 20},
        tool_call_id="call-q1",
        name=_session_api_projection.USER_QUESTION,
        result=None,
    )
    question_done = ToolResultHistoryEntry(
        **{**_base("q-1:result", 5), "updated_at": 25},
        tool_call_id="call-q1",
        name=_session_api_projection.USER_QUESTION,
        result={
            "structured_content": {"answers": [{"question": "Pick", "answer": "A"}]}
        },
    )

    # Do / Assert 1: message source changes from turn_start to steering when earlier opener appears
    _reset([later_user], kept=kept)
    with_earlier = _reset([earlier_user, later_user], kept=kept)
    assert with_earlier == _reset([earlier_user, later_user])

    # Do / Assert 2: different session_id does not reuse entries from SESSION_ID
    other_projection = ApiHistoryProjection(
        "session-other", (ROOT,), read_projections=kept
    )
    other_history = other_projection.reset([earlier_user])
    assert other_history == ApiHistoryProjection("session-other", (ROOT,)).reset([
        earlier_user
    ])
    assert other_history[0].session_id == "session-other"

    # Do / Assert 3: USER_QUESTION result completing across resets updates settled callback
    _reset([question_call, question_running], kept=kept)
    settled = _reset([question_call, question_done], kept=kept)
    assert settled == _reset([question_call, question_done])
