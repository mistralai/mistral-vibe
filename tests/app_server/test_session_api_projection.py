"""Vibe's public history kept in step with Session API history events."""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
import itertools
from pathlib import Path
import random
from types import SimpleNamespace
from typing import Any, Literal, cast

from pydantic import JsonValue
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
    Outcome,
    Page,
    ProtocolError,
    ReasoningHistoryEntry,
    TextContentBlock,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
    UnknownHistoryEntry,
)
from vibe.app_server import _session_api_projection, _unified_history_projection
from vibe.app_server._approval_timeout import approval_timeout_reason
from vibe.app_server._earlier_inputs import EarlierInputs, _Found
from vibe.app_server._history_pages import (
    HistoryCursor,
    StaleHistoryCursor,
    resolve_cursor,
)
from vibe.app_server._patch import make_json_patch
from vibe.app_server._session_api_path import SessionApiPath, _RecordHistoryPages
from vibe.app_server._session_api_projection import (
    ApiHistoryProjection,
    EntryChange,
    ReadProjections,
    runtime_notice_data,
)
from vibe.app_server._session_api_session import SessionReadResponse, StampedRead
from vibe.app_server._unified_history_projection import project_raw_history_entry
from vibe.app_server.approvals.gate import USER_DENIAL_REASON
from vibe.app_server.models import (
    AnsweredCallbackState,
    CancelledCallbackState,
    CompletedEffectState,
    DiscardedGenerationOutcome,
    FileEditEffectDetail,
    FileEditEffectOutput,
    FileWriteEffectDetail,
    FileWriteEffectOutput,
    PublicAgentResultEntry,
    PublicCallbackEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicReasoningEntry,
    UserAnswer,
    UserInputCallbackOutput,
    UserQuestionResult,
)
from vibe.app_server.protocol import PageRequest, SessionHistoryListParams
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
            history.extend(
                project_raw_history_entry(
                    raw, tuple(display_roots), session_id=SESSION_ID
                )
            )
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


@pytest.mark.parametrize(
    ("message", "details", "expected"),
    [
        pytest.param(
            USER_DENIAL_REASON,
            None,
            ("tool_denied", "skip", "ask", "user"),
            id="the user's denial",
        ),
        pytest.param(
            approval_timeout_reason(300),
            None,
            ("tool_denied", "skip", "ask", "user"),
            id="an approval nobody answered",
        ),
        pytest.param(
            approval_timeout_reason(300, fast_failed=True),
            None,
            ("tool_denied", "skip", "ask", "user"),
            id="an approval skipped after earlier ones went unanswered",
        ),
        pytest.param(
            "Tool call denied by permission policy.",
            None,
            ("tool_denied", "skip", "never", "never"),
            id="a refusal with a generic reason",
        ),
        pytest.param(
            "Tool 'file_system.bash' is disabled",
            None,
            ("tool_denied", "skip", "never", "never"),
            id="the settings' refusal",
        ),
        pytest.param(
            "Permission denied: /work/a.txt",
            {"path": "/work/a.txt"},
            ("permission_denied", None, None, None),
            id="the operating system's refusal",
        ),
    ],
)
def test_a_refused_target_call_reads_as_who_refused_it(
    message: str, details: dict[str, str] | None, expected: tuple[str | None, ...]
) -> None:
    """The result keeps the reason; the source comes from what refused the call."""
    # Prepare
    result = ToolResultHistoryEntry.model_validate({
        **_completed_result().model_dump(by_alias=True),
        "annotations": {},
        "error": {
            "code": "permission_denied",
            "message": message,
            "retryable": False,
            "details": details,
        },
    })

    # Do
    state = _session_api_projection._unannotated_state("file_system.bash", result)

    # Assert
    error = state["error"]
    display = state["display"]
    assert isinstance(error, dict)
    assert isinstance(display, dict)
    assert error["message"] == message
    assert display["message"] == message
    assert (
        error["code"],
        state.get("decision"),
        state.get("approvalType"),
        state.get("approvalSource"),
    ) == expected


@pytest.mark.parametrize(
    ("code", "details"),
    [
        pytest.param(
            "permission_denied",
            {"path": "/work/a.txt"},
            id="an operating system refusal",
        ),
        pytest.param("tool_failed", {"exitCode": 2}, id="another failure"),
    ],
)
def test_a_failed_target_call_keeps_the_details_of_its_error(
    code: str, details: dict[str, object]
) -> None:
    # Prepare
    result = ToolResultHistoryEntry.model_validate({
        **_completed_result().model_dump(by_alias=True),
        "annotations": {},
        "error": {
            "code": code,
            "message": "It failed",
            "retryable": False,
            "details": details,
        },
    })

    # Do
    state = _session_api_projection._unannotated_state("file_system.bash", result)

    # Assert
    error = state["error"]
    assert isinstance(error, dict)
    assert error["details"] == details


@pytest.mark.parametrize(
    ("name", "expected"),
    [("exec", "Running exec"), ("file_system.bash", "Running command")],
)
def test_running_tool_without_display_does_not_ask_for_approval(
    name: str, expected: str
) -> None:
    call = ToolCallHistoryEntry(
        **_base("tool:call", 1),
        tool_call_id="call-1",
        tool_kind="builtin",
        name=name,
        arguments={"command": "pwd"},
    )
    result = ToolResultHistoryEntry(
        **_base("tool:result", 2, generating=True), tool_call_id="call-1", name=name
    )

    entry = _public(_projection([call, result]), "tool")

    assert entry["state"]["status"] == "running"
    assert entry["detail"]["display"]["verb"] == "Running"
    assert entry["detail"]["display"]["statusText"] == expected


@pytest.mark.parametrize(
    ("tool_kind", "expected"),
    [
        pytest.param("connector", "channel_not_found", id="a connector's tool"),
        pytest.param("mcp", "channel_not_found", id="an MCP server's tool"),
        pytest.param("builtin", None, id="a built-in tool"),
    ],
)
def test_a_failed_target_provided_tool_call_shows_its_error_as_output(
    tool_kind: Literal["connector", "mcp", "builtin"], expected: str | None
) -> None:
    """*Prepare*: A target call of a tool of each kind, whose result is only
        an error, as the target runtime records a failed provided tool.
    *Do*: Project the call.
    *Assert*: An MCP or connector call's output text is the error's text, as
        on the local runtime; a built-in call's has none.
    """
    # Prepare
    call = ToolCallHistoryEntry(
        **_base("effect-slack:call", 1),
        tool_call_id="call-slack",
        tool_kind=tool_kind,
        name="connector_slack.slack_read_thread",
        arguments={"channel_id": "C0"},
    )
    result = ToolResultHistoryEntry(
        **_base("effect-slack:result", 2),
        tool_call_id="call-slack",
        name="connector_slack.slack_read_thread",
        error=ProtocolError(
            code="mcp_tool_execution_failed", message="channel_not_found"
        ),
    )

    # Do
    effect = _session_api_projection._raw_effect(call, SESSION_ID, result)

    # Assert
    state = effect["state"]
    assert isinstance(state, dict)
    assert state["status"] == "failed"
    assert state.get("outputText") == expected


@pytest.mark.parametrize(
    ("command", "stdout", "display"),
    [
        pytest.param(
            "ls /missing",
            "",
            {"success": False, "verb": "Ran", "message": "ls /missing"},
            id="a command",
        ),
        pytest.param(
            "grep -c needle /etc/hosts",
            "0\n",
            {"success": False, "verb": "Ran", "message": "grep -c needle /etc/hosts"},
            id="a grep the shell projection does not parse",
        ),
        pytest.param(
            "grep -rn needle src",
            "",
            {"success": True, "verb": "Searched", "message": "needle (0 matches)"},
            id="a grep that matched nothing",
        ),
    ],
)
def test_a_target_command_that_exits_non_zero_completes_as_on_a_local_session(
    command: str, stdout: str, display: dict[str, object]
) -> None:
    """*Prepare*: A target ``bash`` call whose command exited with 1, which the
        target runtime fails with ``command_failed`` beside its output.
    *Do*: Reset a projection from it.
    *Assert*: It completes with the local runtime's shell display, which reads
        the exit code, and keeps its output, with no error.
    """
    # Prepare
    stderr = "" if stdout or "grep -rn" in command else "ls: /missing: No such file\n"
    entries: list[HistoryEntry] = [
        ToolCallHistoryEntry(
            **_base("bash-1:call", 2),
            tool_call_id="call-bash",
            tool_kind="builtin",
            name="file_system.bash",
            arguments={"command": command},
        ),
        ToolResultHistoryEntry.model_validate({
            **_base("bash-1:result", 3),
            "tool_call_id": "call-bash",
            "name": "file_system.bash",
            "result": {
                "command": command,
                "stdout": stdout,
                "stderr": stderr,
                "returncode": 1,
                "was_truncated": False,
            },
            "error": {
                "code": "command_failed",
                "message": "Command failed. Return code: 1",
                "retryable": False,
                "details": {"command": command, "returncode": 1},
            },
        }),
    ]

    # Do
    entry = _public(_projection(entries), "bash-1")

    # Assert
    state = entry["state"]
    assert state["status"] == "completed"
    assert "error" not in state
    assert {key: state["display"][key] for key in display} == display
    assert state["outputText"] == stdout + stderr


# The target runtime's file change annotations, as its `sandbox_helpers`
# package names them. Spelled out to pin the contract.
_TARGET_PREVIEW_KEY = "mistralai.vibe.harness.file_diff_preview_blocks"
_TARGET_PREVIOUS_KEY = "mistralai.vibe.harness.file_previous_content"


def _target_file_call(
    name: str, arguments: dict[str, JsonValue], result: dict[str, JsonValue]
) -> list[HistoryEntry]:
    return [
        ToolCallHistoryEntry(
            **_base("file-1:call", 2),
            tool_call_id="call-file",
            tool_kind="builtin",
            name=name,
            arguments=arguments,
        ),
        ToolResultHistoryEntry(
            **_base("file-1:result", 3),
            tool_call_id="call-file",
            name=name,
            result=result,
            annotations={
                _TARGET_PREVIEW_KEY: [
                    {
                        "old_start_line": 2,
                        "new_start_line": 2,
                        "old_lines": ["port = 80\n"],
                        "new_lines": ["port = 8080\n"],
                    }
                ],
                _TARGET_PREVIOUS_KEY: "[server]\nport = 80\n",
            },
        ),
    ]


def test_a_target_edit_shows_its_diff_and_the_text_it_replaced() -> None:
    """*Prepare*: A target ``edit`` call whose result entry carries the
        runtime's diff blocks and replaced text as annotations.
    *Do*: Reset a projection from it.
    *Assert*: It shows as a file edit with the diff and the replaced text, as
        on a local Session.
    """
    # Prepare
    entries = _target_file_call(
        "file_system.edit",
        {"file_path": FILE, "old_string": "port = 80", "new_string": "port = 8080"},
        {"file": FILE, "lines_changed": 1, "warnings": []},
    )

    # Do
    entry = next(
        entry for entry in _projection(entries).history if entry.id == "file-1"
    )

    # Assert
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.detail, FileEditEffectDetail)
    assert isinstance(entry.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(entry.state.output)
    assert output.previous_content == "[server]\nport = 80\n"
    assert [
        (item.start_line, item.new_start_line, item.old_text, item.new_text)
        for item in output.occurrences
    ] == [(2, 2, "port = 80\n", "port = 8080\n")]


def test_a_target_write_over_an_existing_file_keeps_the_text_it_replaced() -> None:
    """*Prepare*: A target ``write_file`` call over an existing file whose
        result entry carries the runtime's replaced text as an annotation.
    *Do*: Reset a projection from it.
    *Assert*: It shows as an update that carries the replaced text.
    """
    # Prepare
    entries = _target_file_call(
        "file_system.write_file",
        {"path": FILE, "content": "[server]\nport = 8080\n"},
        {"path": FILE, "bytes_written": 21, "file_existed": True},
    )

    # Do
    entry = next(
        entry for entry in _projection(entries).history if entry.id == "file-1"
    )

    # Assert
    assert isinstance(entry, PublicEffectEntry)
    assert isinstance(entry.detail, FileWriteEffectDetail)
    assert isinstance(entry.state, CompletedEffectState)
    output = FileWriteEffectOutput.model_validate(entry.state.output)
    assert output.file_existed is True
    assert output.previous_content == "[server]\nport = 80\n"


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        pytest.param(
            {"file": FILE, "_meta": {"trace": "t-1"}},
            {
                "file": FILE,
                "_meta": {
                    "trace": "t-1",
                    _TARGET_PREVIEW_KEY: [
                        {
                            "old_start_line": 2,
                            "new_start_line": 2,
                            "old_lines": ["port = 80\n"],
                            "new_lines": ["port = 8080\n"],
                        }
                    ],
                    _TARGET_PREVIOUS_KEY: "[server]\nport = 80\n",
                },
            },
            id="a result with its own _meta",
        ),
        pytest.param("Edited app.py", "Edited app.py", id="a result that is no object"),
    ],
)
def test_a_target_file_calls_annotations_join_the_meta_of_an_object_result(
    result: JsonValue, expected: JsonValue
) -> None:
    """*Prepare*: A target ``edit`` result entry carrying the runtime's file
        change annotations, its result an object with its own ``_meta`` or a
        bare text.
    *Do*: Project the call.
    *Assert*: The annotations join the object's ``_meta`` beside what it
        held; a result that is no object stays as it is.
    """
    # Prepare
    call, entry = _target_file_call(
        "file_system.edit",
        {"file_path": FILE, "old_string": "port = 80", "new_string": "port = 8080"},
        {},
    )
    assert isinstance(call, ToolCallHistoryEntry)
    assert isinstance(entry, ToolResultHistoryEntry)
    entry = entry.model_copy(update={"result": result})

    # Do
    effect = _session_api_projection._raw_effect(call, SESSION_ID, entry)

    # Assert
    state = effect["state"]
    assert isinstance(state, dict)
    assert state["output"] == expected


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


def test_index_of_says_whether_an_entry_is_the_first_one_its_api_entry_shows() -> None:
    """*Prepare*: A projection holding a skill invocation: one API entry that
    shows as a message and a skill effect.
    *Do*: Ask for the position of each.
    *Assert*: Both are at the API entry's index, and only the message is the
    first public entry it shows.
    """
    projection = _projection([_skill_message()])

    assert projection.index_of("user-1") == (0, True)
    assert projection.index_of("user-1:invoked-skill:lint") == (0, False)
    assert projection.index_of("missing") is None


class _IndexPager:
    """The record read backward, a page at a time, with ``index:N`` cursors."""

    def __init__(self, entries: Sequence[HistoryEntry]) -> None:
        self.entries = list(entries)

    async def page(self, _session_id: str, request: Any) -> Any:
        end = (
            len(self.entries)
            if request.cursor is None
            else int(request.cursor.split(":")[1])
        )
        start = max(0, end - request.limit)
        return Page[HistoryEntry](
            items=list(reversed(self.entries[start:end])),
            next_cursor=f"index:{start}" if start else None,
        )


@pytest.mark.asyncio
async def test_a_page_from_a_window_that_starts_on_a_skill_effect_holds_its_message() -> (
    None
):
    """*Prepare*: A Turn whose user message invokes a skill, so that the message
    and its skill effect are two public entries of one API entry, and a window
    that starts on the skill effect.
    *Do*: Read the older page from the cursor the window's first entry gives.
    *Assert*: The page holds the API entry, so the user message shows; without
    the anchor it would be on no page.
    """
    skill = _skill_message()
    entries = [
        MessageHistoryEntry(
            **_base("before", 0), role="assistant", content=[TextContentBlock(text="a")]
        ),
        skill.model_copy(update={"index": 1}),
        _assistant("answer", generating=False, updated_at=12).model_copy(
            update={"index": 2}
        ),
    ]
    projection = _projection(entries)
    index, starts_its_entry = cast(
        tuple[int, bool], projection.index_of("user-1:invoked-skill:lint")
    )
    pager = _IndexPager(entries)
    path = cast(Any, SimpleNamespace(commands=SimpleNamespace(on_target=False)))
    path._history_page = pager.page
    path._filled_page = partial(SessionApiPath._filled_page, path)
    cursor = HistoryCursor(SESSION_ID, 0, index, include_anchor=not starts_its_entry)

    page = await _RecordHistoryPages(path).read_page(
        SESSION_ID, cursor, epoch=0, limit=10, byte_cap=10_000, newer_at=False
    )

    assert [entry.id for entry in page.entries] == ["user-1", "before"]


def _path_holding(projection: ApiHistoryProjection) -> Any:
    path = cast(Any, SimpleNamespace(_adapter=SimpleNamespace(session_id=SESSION_ID)))
    path._adapter.history_generation = 7
    path._states = {
        SESSION_ID: SimpleNamespace(history_projection=projection, history_epoch=3)
    }
    return path


def test_the_cursor_before_a_window_that_starts_on_a_skill_effect_includes_its_entry() -> (
    None
):
    """*Prepare*: A window of a Session whose first public entry is the skill
    effect of a user message.
    *Do*: Ask for the cursor before that entry, and for the cursor of the
    held entry an earlier build's client sends by ID.
    *Assert*: Both include the API entry they start inside, so the message
    shows on the older page; before the effect itself, none does.
    """
    projection = _projection([_skill_message()])
    path = _path_holding(projection)
    state = path._states[SESSION_ID]

    from_window = resolve_cursor(
        SessionApiPath.older_cursor(path, state, "user-1:invoked-skill:lint") or "",
        session_id=SESSION_ID,
        epoch=3,
    )
    from_id = SessionApiPath._cursor_of_held_entry(path, "user-1:invoked-skill:lint", 3)
    from_message = resolve_cursor(
        SessionApiPath.older_cursor(path, state, "user-1") or "",
        session_id=SESSION_ID,
        epoch=3,
    )

    assert from_window is not None and from_window.include_anchor
    assert from_id is not None and from_id.include_anchor
    assert from_message is not None and not from_message.include_anchor


def test_a_cursor_takes_the_generation_its_state_was_read_in() -> None:
    """*Prepare*: A held state read in generation 3, while the app server is in
    generation 7 (a rewind cut the history since).
    *Do*: Make the cursor before its window, and the cursor of one of its
    entries an earlier build's client names.
    *Assert*: Both carry generation 3, so they read stale in generation 7:
    their positions are those of the history the rewind removed.
    """
    projection = _projection([_skill_message()])
    path = _path_holding(projection)
    state = path._states[SESSION_ID]

    window = SessionApiPath.older_cursor(path, state, "user-1")
    held = SessionApiPath._cursor_of_held_entry(path, "user-1", 7)

    assert held is not None and held.epoch == 3
    with pytest.raises(StaleHistoryCursor):
        resolve_cursor(window or "", session_id=SESSION_ID, epoch=7)


@pytest.mark.asyncio
async def test_an_entry_id_of_a_state_from_an_earlier_generation_is_stale() -> None:
    """*Prepare*: A held state read in generation 3 while the app server is in
    generation 7, and an earlier build's client that names one of its entries.
    *Do*: List the history before that entry.
    *Assert*: The request is refused as stale, not read from a position of the
    history a rewind removed.
    """
    projection = _projection([_skill_message()])
    path = _path_holding(projection)
    refusal = RuntimeError("stale")

    async def stale_cursor() -> RuntimeError:
        return refusal

    path._cursor_of_held_entry = partial(SessionApiPath._cursor_of_held_entry, path)
    path._stale_cursor = stale_cursor
    params = SessionHistoryListParams(
        session_id=SESSION_ID, page=PageRequest(limit=10, cursor="user-1")
    )

    with pytest.raises(RuntimeError) as refused:
        await SessionApiPath.list_older(path, params)

    assert refused.value is refusal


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


@pytest.mark.parametrize(
    "result",
    [
        # A ``post_tool`` hook's deny replaced the answer: no structured content.
        {"type": "success", "content": [{"type": "text", "text": "Denied"}]},
        # A client answered badly before the app server refused such answers.
        {"type": "success", "content": [], "structured_content": {"cancelled": True}},
    ],
)
def test_a_settled_question_whose_result_holds_no_answer_shows_as_cancelled(
    result: JsonValue,
) -> None:
    """*Prepare*: A question to the user whose stored result holds no answer.
    *Do*: Reset a projection from it.
    *Assert*: The history reads, and the question shows as cancelled rather
        than failing every read of the Session (VIBE-6653).
    """
    # Prepare
    entries: list[HistoryEntry] = [
        _question_call(),
        _question_result().model_copy(update={"result": result}),
    ]

    # Do
    history = _projection(entries).history

    # Assert
    callback = history[-1]
    assert isinstance(callback, PublicCallbackEntry)
    assert callback.callback_id == "user-input-turn-1-question-1"
    assert callback.state == CancelledCallbackState(
        reason="The answer to this question could not be read"
    )


def test_a_live_resolution_does_not_settle_an_unshown_question() -> None:
    """*Prepare*: A question the model asked with a request no client can
        show, resolved as one that could not be delivered.
    *Do*: Settle it in a live projection, as its resolution does.
    *Assert*: The live history is the one a reopen reads: no unreadable
        notice under the question's ID.
    """
    # Prepare
    call = _question_call().model_copy(update={"arguments": {"questions": []}})
    entries: list[HistoryEntry] = [call, _question_result()]
    projection = _projection(entries)
    callback_id = "user-input-turn-1-question-1"
    settled: dict[str, Any] = {
        "type": "callback",
        "id": callback_id,
        "callbackId": callback_id,
        "sessionId": SESSION_ID,
        "turnId": "turn-1",
        "createdAt": 10,
        "updatedAt": 11,
        "generationStatus": "completed",
        "relatedEntryId": "effect-question",
        "inputEntryId": None,
        "title": "User input required",
        "detail": {
            "kind": "user_input",
            "request": {"questions": []},
            "relatedEntryId": "effect-question",
        },
        "state": {"status": "cancelled", "reason": "Nobody answered"},
    }

    # Do
    projection.settle_question("turn-1", "question-1", settled)

    # Assert
    assert projection.history == _projection(entries).history
    assert callback_id not in [entry.id for entry in projection.history]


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


@pytest.mark.parametrize(
    ("via", "details", "expected_details"),
    [
        pytest.param("reset", None, {}, id="history-default-details"),
        pytest.param("apply", None, {}, id="live-default-details"),
        pytest.param(
            "apply",
            {"reason": "restart"},
            {"reason": "restart"},
            id="live-explicit-details",
        ),
    ],
)
def test_a_target_resume_checkpoint_shows_as_a_local_one(
    via: str, details: dict[str, Any] | None, expected_details: dict[str, Any]
) -> None:
    """*Prepare*: A Turn with a user message and a ``resume`` checkpoint as the
        target runtime records it.
    *Do*: Project it through a history reset or a live ``HistoryEntryAddedEvent``
        with ``inputs_from_history=True``.
    *Assert*: It projects as Vibe's ``resumed`` checkpoint with the same message,
        defaults ``None`` details to ``{}`` for local parity, preserves explicit
        details, and keeps ``inputEntryId`` unset.
    """
    user = MessageHistoryEntry(
        **_base("user-1", 0), role="user", content=[TextContentBlock(text="keep going")]
    )
    entry = CheckpointHistoryEntry(
        **_base("resume-1", 1),
        checkpoint_kind="resume",
        message="Resumed after a restart",
        details=details,
    )
    projection = ApiHistoryProjection(SESSION_ID, [ROOT], inputs_from_history=True)
    if via == "reset":
        projection.reset([user, entry])
    else:
        projection.reset([user])
        changes = projection.apply(HistoryEntryAddedEvent(entry=entry))
        assert [change.entry.id for change in changes] == ["resume-1"]

    public = _public(projection, "resume-1")

    assert public["type"] == "checkpoint"
    assert public["kind"] == "resumed"
    assert public["message"] == "Resumed after a restart"
    assert public["details"] == expected_details
    assert public["inputEntryId"] is None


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


def test_a_tool_approval_recorded_after_its_entry_annotates_the_full_window() -> None:
    """*Prepare*: A Session API path that linked a terminal tool entry before
        its approval line landed.
    *Do*: Record the approval on the adapter and link again with no projection
        changes.
    *Assert*: The previously linked entry receives its approval decision, type,
        source, and note.
    """
    from types import SimpleNamespace

    from vibe.app_server._session_api_path import ApiSessionState, SessionApiPath
    from vibe.app_server._tool_approvals import RecordedApproval
    from vibe.app_server.models import CompletedEffectState, PublicEffectEntry

    # Prepare
    approvals: dict[tuple[str, str], RecordedApproval] = {}
    path = SessionApiPath(
        cast(
            Any,
            SimpleNamespace(
                _mcp_apps=_RecordingApps(),
                _plugin_owners=_RecordingApps(),
                _tool_approvals=approvals,
            ),
        ),
        cast(Any, SimpleNamespace(approvals=None)),
    )
    state = ApiSessionState(SESSION_ID, [ROOT])
    state.history_projection.reset(_entries(_steps()))
    client = _client_state([])
    first = path._linked_history(state, client)
    effect = next(
        entry
        for entry in first
        if isinstance(entry, PublicEffectEntry)
        and isinstance(entry.state, CompletedEffectState)
        and entry.tool_call_id is not None
    )
    assert isinstance(effect.state, CompletedEffectState)
    assert effect.state.decision is None

    # Do
    assert effect.tool_call_id is not None
    approvals[(SESSION_ID, effect.tool_call_id)] = RecordedApproval(
        decision="execute", type="ask", source="user", note="approved fast"
    )
    second = path._linked_history(state, client)

    # Assert
    updated = next(entry for entry in second if entry.id == effect.id)
    assert isinstance(updated, PublicEffectEntry)
    assert isinstance(updated.state, CompletedEffectState)
    assert updated.state.decision == "execute"
    assert updated.state.approval_type == "ask"
    assert updated.state.approval_source == "user"
    assert updated.state.display is not None
    assert updated.state.display.approval_note == "approved fast"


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


def _meta_block(text: str, meta: dict[str, Any]) -> list[Any]:
    return [TextContentBlock(text=text, meta=meta)]


def test_a_target_sessions_messages_show_as_the_local_runtime_shows_them() -> None:
    """*Prepare*: A target Session's history: a fired loop's prompt, the message
        that started its Turn; then a user message with a plugin chip,
        which Vibe sent with its title and report-back blocks appended.
    *Do*: Project it.
    *Assert*: The loop prompt is the Turn's start message with its marker, the
        user's message reads back as the client sent it, without Vibe's
        blocks.
    """
    # Prepare
    from vibe.app_server._session_message import handed_task_text, session_title_text
    from vibe.app_server._vibe_annotations import USER_DISPLAY_CONTENT

    loop: dict[str, JsonValue] = {
        "type": "vibe.scheduled_loop",
        "loopId": "loop-1",
        "firedAt": 5,
    }
    mention: dict[str, JsonValue] = {"type": "vibe.plugin_mention", "name": "linear"}
    chip_copy: dict[str, Any] = {
        "version": "1",
        "host": "code-local",
        "content": [{"type": "text", "text": "@linear now"}, mention],
    }
    entries: list[Any] = [
        MessageHistoryEntry(
            **{**_base("loop-1", 0), "turn_id": "turn-0"},
            role="user",
            content=_meta_block(
                "check CI",
                {
                    USER_DISPLAY_CONTENT: {
                        "version": "1",
                        "host": "vibe",
                        "content": [loop],
                    }
                },
            ),
        ),
        MessageHistoryEntry(
            **_base("user-1", 1),
            role="user",
            content=[
                *_meta_block("@linear now", {USER_DISPLAY_CONTENT: chip_copy}),
                TextContentBlock(text=session_title_text("Fix the build")),
                TextContentBlock(
                    text=handed_task_text("starter-1", asks_with_request_answer=False)
                ),
            ],
        ),
    ]

    # Do
    history = _projection(entries).history

    # Assert
    assert [entry.id for entry in history] == ["loop-1", "user-1"]
    fired, user = cast(list[PublicMessageEntry], history)
    assert (fired.role, fired.source, fired.text) == ("user", "turn_start", "check CI")
    assert fired.user_display_content is not None
    assert fired.user_display_content.content == [loop]
    assert user.user_display_content is not None
    assert user.user_display_content.model_dump() == chip_copy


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


def _spawn_call(
    arguments: dict[str, Any], *, tool_kind: Literal["builtin", "local"] = "builtin"
) -> ToolCallHistoryEntry:
    return ToolCallHistoryEntry(
        **_base("spawn-1:call", 2),
        tool_call_id="typescript:1:x:0:tool:0",
        tool_kind=tool_kind,
        name="agents.spawn",
        arguments=arguments,
    )


def _spawn_result(
    *, error: str | None = None, generating: bool = False
) -> ToolResultHistoryEntry:
    return ToolResultHistoryEntry(
        **_base("spawn-1:result", 3, generating=generating),
        tool_call_id="typescript:1:x:0:tool:0",
        name="agents.spawn",
        result=None if error is not None or generating else {"type": "success"},
        error=ProtocolError(code="refused", message=error) if error else None,
    )


@pytest.mark.parametrize(
    ("arguments", "agent"),
    [
        ({"name": "helper", "message": "look", "instructions": "You help."}, "generic"),
        ({"name": "rev", "message": "review", "config_name": "reviewer"}, "reviewer"),
    ],
)
def test_a_target_spawn_is_the_subagent_card_the_local_runtime_shows(
    arguments: dict[str, str], agent: str
) -> None:
    """*Prepare*: A spawn the target runtime ran, a plain built-in call with no
        Vibe detail, and its bare success.
    *Do*: Reset a projection from them, while it runs, then settled.
    *Assert*: The spawn is the local runtime's subagent card, named by the spawn
        so clients attach the subagent's result to it, with no output.
    """
    # Do
    running = _public(
        _projection([_spawn_call(arguments), _spawn_result(generating=True)]), "spawn-1"
    )
    settled = _public(_projection([_spawn_call(arguments), _spawn_result()]), "spawn-1")

    # Assert
    name = arguments["name"]
    for entry in (running, settled):
        assert entry["detail"]["kind"] == "subagent"
        assert entry["detail"]["agentName"] == name
        assert entry["detail"]["input"] == {
            "task": arguments["message"],
            "agent": agent,
        }
        assert entry["detail"]["display"]["settledMessage"] == f"Started {name}"
    assert running["state"]["status"] == "running"
    assert settled["state"]["status"] == "completed"
    assert settled["state"]["display"]["message"] == name
    assert settled["state"].get("output") is None


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param(
            [_spawn_call({"name": "helper"}), _spawn_result(error="name taken")],
            id="failed",
        ),
        pytest.param([_spawn_call({"message": "look"}), _spawn_result()], id="unnamed"),
        pytest.param([_spawn_call({"name": ""}), _spawn_result()], id="empty name"),
        pytest.param(
            [
                _spawn_call({"name": "helper"}),
                _spawn_result().model_copy(
                    update={
                        "annotations": {
                            "vibe.effect": {
                                "detail": {
                                    "kind": "tool",
                                    "toolName": "agents.spawn",
                                    "input": {"name": "helper"},
                                    "display": {
                                        "summary": "agents.spawn",
                                        "verb": "Running",
                                        "message": "agents.spawn",
                                        "settledVerb": "Ran",
                                        "settledMessage": "agents.spawn",
                                        "statusText": "Running agents.spawn",
                                    },
                                },
                                "state": {
                                    "status": "completed",
                                    "display": {"success": True, "message": "ran"},
                                },
                                "title": "agents.spawn",
                            }
                        }
                    }
                ),
            ],
            id="Vibe detail",
        ),
        pytest.param(
            [_spawn_call({"name": "vm"}, tool_kind="local"), _spawn_result()],
            id="provided tool",
        ),
    ],
)
def test_a_spawn_that_started_no_subagent_stays_a_plain_tool_call(
    entries: list[HistoryEntry],
) -> None:
    """A failed spawn, as the local runtime keeps one that started no subagent
    (a card would take another subagent's result by name), a tool that is not
    the runtime's spawn, and a call whose runtime gave its own Vibe detail.
    """
    entry = _public(_projection(entries), "spawn-1")

    assert entry["detail"]["kind"] == "tool"
    assert entry["detail"]["toolName"] == "agents.spawn"


def _turn_message(
    entry_id: str,
    index: int,
    role: Literal["user", "assistant"],
    *,
    turn_id: str = "turn-1",
    injected: bool = False,
) -> MessageHistoryEntry:
    meta: dict[str, JsonValue] | None = {"vibe.injected": True} if injected else None
    base = {**_base(entry_id, index), "turn_id": turn_id}
    return MessageHistoryEntry(
        **base, role=role, content=[TextContentBlock(text=entry_id, meta=meta)]
    )


def _steered_turn() -> list[HistoryEntry]:
    """A Turn that ran a tool and was steered; then a Turn Vibe's own hidden
    prompt started.
    """
    return [
        _turn_message("user-1", 0, "user"),
        ToolCallHistoryEntry(
            **_base("effect-read:call", 1),
            tool_call_id="call-read",
            tool_kind="builtin",
            name="read_file",
            arguments={"path": FILE},
        ),
        ToolResultHistoryEntry(
            **_base("effect-read:result", 2),
            tool_call_id="call-read",
            name="read_file",
            result="text",
        ),
        _turn_message("steer-1", 3, "user"),
        _turn_message("assistant-1", 4, "assistant"),
        _turn_message("retry-1", 5, "user", turn_id="turn-2", injected=True),
        _turn_message("assistant-2", 6, "assistant", turn_id="turn-2"),
    ]


def _inputs(history: Sequence[PublicHistoryEntry]) -> dict[str, str | None]:
    return {entry.id: entry.input_entry_id for entry in history}


_STEERED_TURN_INPUTS = {
    "user-1": None,
    "effect-read": "user-1",
    "steer-1": None,
    "assistant-1": "steer-1",
    "assistant-2": None,
}


def test_a_target_sessions_entries_answer_the_last_user_message_of_their_turn() -> None:
    """*Prepare*: A target Session's history, whose entries name no input: a
        Turn that ran a tool and was steered, then a Turn Vibe's hidden prompt
        started.
    *Do*: Project it from a read, and again event by event.
    *Assert*: Each entry names the last user message of its Turn before it,
        as the local runtime records it; a user message names none, nor does
        the answer to a hidden prompt. Each Turn answers its latest steer.
    """
    # Prepare
    entries = _steered_turn()
    by_events = ApiHistoryProjection(SESSION_ID, [ROOT], inputs_from_history=True)
    by_events.reset([])

    # Do
    read = ApiHistoryProjection(SESSION_ID, [ROOT], inputs_from_history=True)
    history = read.reset(entries)
    for entry in entries:
        by_events.apply(HistoryEntryAddedEvent(entry=entry))

    # Assert
    assert _inputs(history) == _STEERED_TURN_INPUTS
    assert _inputs(by_events.history) == _STEERED_TURN_INPUTS
    assert (read.turn_input("turn-1"), read.turn_input("turn-2")) == ("steer-1", None)


def test_a_page_cut_inside_a_turn_answers_the_user_message_found_before_it() -> None:
    """*Prepare*: A target Session's Turn of a user message, a tool and a
        steer, read as a page that starts at the tool's call, and what the
        Session's reads found before that page.
    *Do*: Project the page without, then with, what they found.
    *Assert*: Without it the page's entries name no input; with it they name it,
        and the steer that follows in the page takes over for the answer.
    """
    # Prepare
    page = _steered_turn()[1:5]
    found = EarlierInputs(lambda: 0, byte_cap=1000)
    found._found["turn-1"] = _Found((0, "user-1"), 0, 1, 0, False)

    # Do
    alone = ApiHistoryProjection(SESSION_ID, [ROOT], inputs_from_history=True)
    cut = ApiHistoryProjection(
        SESSION_ID, [ROOT], inputs_from_history=True, earlier_inputs=found
    )

    # Assert
    assert _inputs(alone.reset(page))["effect-read"] is None
    assert _inputs(cut.reset(page)) == {
        "effect-read": "user-1",
        "steer-1": None,
        "assistant-1": "steer-1",
    }


@pytest.mark.parametrize(
    "opening",
    [
        pytest.param(
            [_turn_message("retry-1", 0, "user", injected=True)], id="hidden prompt"
        ),
        pytest.param([], id="start outside the page"),
    ],
)
def test_a_steer_not_taken_yet_is_no_input_of_a_turn_it_did_not_start(
    opening: list[HistoryEntry],
) -> None:
    """*Prepare*: A target Session's Turn whose start is not shown (Vibe's
        hidden prompt) or not in the page, with a tool call a steer follows.
    *Do*: Ask for the Turn's input, then add the model's answer after the steer.
    *Assert*: The history names no input until an answer follows the steer, so
        the Turn keeps the input its details name, as the local runtime keeps
        its input until the model takes the steer.
    """
    # Prepare
    projection = ApiHistoryProjection(SESSION_ID, [ROOT], inputs_from_history=True)
    projection.reset([
        *opening,
        ToolCallHistoryEntry(
            **_base("effect-read:call", 1),
            tool_call_id="call-read",
            tool_kind="builtin",
            name="read_file",
            arguments={"path": FILE},
        ),
        _turn_message("steer-1", 2, "user"),
    ])

    # Do
    waiting = projection.turn_input("turn-1")
    projection.apply(
        HistoryEntryAddedEvent(entry=_turn_message("assistant-1", 3, "assistant"))
    )

    # Assert
    assert (waiting, projection.turn_input("turn-1")) == (None, "steer-1")


@pytest.mark.parametrize("inputs_from_history", [True, False], ids=["target", "local"])
def test_only_a_shown_user_message_or_an_unread_entry_may_be_a_turns_input(
    inputs_from_history: bool,
) -> None:
    """*Prepare*: A page holding Vibe's hidden prompt, a subagent's result and
        a user message.
    *Do*: Ask which may be a Turn's input, and for an entry outside the page.
    *Assert*: On a target Session the hidden prompt and the result may not, as
        the local runtime names neither; a local Session's Turns keep theirs.
    """
    # Prepare
    projection = ApiHistoryProjection(
        SESSION_ID, [ROOT], inputs_from_history=inputs_from_history
    )
    projection.reset([
        _turn_message("retry-1", 0, "user", injected=True),
        _target_result({"outcome": "completed", "output": "done"}).model_copy(
            update={"index": 1}
        ),
        _turn_message("user-1", 2, "user"),
    ])

    # Do
    may_be = {
        entry_id: projection.may_be_input(entry_id)
        for entry_id in ["retry-1", "result-1", "user-1", "unread-1"]
    }

    # Assert
    assert may_be == {
        "retry-1": not inputs_from_history,
        "result-1": not inputs_from_history,
        "user-1": True,
        "unread-1": True,
    }


def test_a_notice_context_or_subagent_result_names_no_input_as_on_the_local_runtime() -> (
    None
):
    """*Prepare*: A target Session's Turn holding a Vibe notice, a subagent's
        result and shown context sent to the model after its message.
    *Do*: Project it.
    *Assert*: None names an input: the local runtime links none of them.
    """
    # Prepare
    entries: list[HistoryEntry] = [
        _turn_message("user-1", 0, "user"),
        NoticeHistoryEntry(
            **_base("notice-1", 1),
            level="info",
            message="Agent changed",
            details={"kind": "agent_changed", "agentName": "plan"},
        ),
        _target_result({
            "outcome": "failed",
            "error": {"message": "Timed out.", "retryable": True},
        }).model_copy(update={"index": 2}),
        InputContextMessageHistoryEntry(
            **_base("context-1", 3),
            content=[TextContentBlock(text="CI failed: lint")],
            annotations={"vibe.userDisplayContent": _SUBSCRIPTION_DISPLAY},
        ),
    ]

    # Do
    history = ApiHistoryProjection(SESSION_ID, [ROOT], inputs_from_history=True).reset(
        entries
    )

    # Assert
    assert {entry.id: entry.input_entry_id for entry in history} == dict.fromkeys([
        entry.id for entry in history
    ])
    assert len(history) == 4


def test_a_kept_read_projection_takes_a_steer_that_arrived_since() -> None:
    """*Prepare*: Two reads of a target Session sharing kept projections: the
        first holds the Turn's message and an answer, the second also the
        steer before that answer.
    *Do*: Project both.
    *Assert*: The second read's answer names the steer, not the kept start.
    """
    # Prepare
    kept = ReadProjections()
    first = [
        _turn_message("user-1", 0, "user"),
        _turn_message("assistant-1", 2, "assistant"),
    ]

    # Do
    ApiHistoryProjection(
        SESSION_ID, [ROOT], read_projections=kept, inputs_from_history=True
    ).reset(first)
    second = ApiHistoryProjection(
        SESSION_ID, [ROOT], read_projections=kept, inputs_from_history=True
    ).reset([*first, _turn_message("steer-1", 1, "user")])

    # Assert
    assert _inputs(second)["assistant-1"] == "steer-1"


def test_a_local_sessions_entries_keep_the_input_its_runtime_named() -> None:
    """*Prepare*: A local Session's Turn: an answer its runtime linked to the
        Turn's message, and a notice it linked to none.
    *Do*: Project it, as a local Session (the default) and as if its inputs
        came from history.
    *Assert*: The local Session shows exactly the runtime's links. Worked out
        from history, the runtime's link still wins over the history's.
    """
    # Prepare
    answer = MessageHistoryEntry(
        **_base("assistant-1", 1),
        role="assistant",
        content=[TextContentBlock(text="Done")],
        annotations={"vibe.inputEntryId": "other-1"},
    )
    entries = [_turn_message("user-1", 0, "user"), answer]

    # Do
    local = ApiHistoryProjection(SESSION_ID, [ROOT]).reset([
        *entries,
        _turn_message("assistant-2", 2, "assistant"),
    ])
    recomputed = ApiHistoryProjection(
        SESSION_ID, [ROOT], inputs_from_history=True
    ).reset(entries)

    # Assert
    assert _inputs(local) == {
        "user-1": None,
        "assistant-1": "other-1",
        "assistant-2": None,
    }
    assert _inputs(recomputed) == {"user-1": None, "assistant-1": "other-1"}


def _wait_entries(tool_kind: Literal["builtin", "local"]) -> list[HistoryEntry]:
    return [
        ToolCallHistoryEntry(
            **_base("wait-1:call", 2),
            tool_call_id="call-wait",
            tool_kind=tool_kind,
            name="wait",
            arguments={"timeout_ms": 120_000},
        ),
        ToolResultHistoryEntry(
            **_base("wait-1:result", 3, generating=True),
            tool_call_id="call-wait",
            name="wait",
        ),
    ]


def test_a_target_wait_is_the_local_runtimes_wait() -> None:
    """*Prepare*: A running ``wait``, the built-in the target runtime names as
        the model calls it.
    *Do*: Reset a projection from it.
    *Assert*: It shows as the local runtime's ``self.wait``, waiting for
        background work, so clients show the Turn as waiting.
    """
    # Do
    entry = _public(_projection(_wait_entries("builtin")), "wait-1")

    # Assert
    assert entry["title"] == "self.wait"
    assert entry["detail"]["toolName"] == "self.wait"
    assert entry["detail"]["display"]["statusText"] == "Waiting for background work"


def test_a_provided_tool_named_wait_keeps_its_name() -> None:
    entry = _public(_projection(_wait_entries("local")), "wait-1")

    assert entry["detail"]["toolName"] == "wait"


def _bash_call() -> ToolCallHistoryEntry:
    return ToolCallHistoryEntry(
        **_base("bash-1:call", 2),
        tool_call_id="call-bash",
        tool_kind="builtin",
        name="file_system.bash",
        arguments={"command": "./build.sh"},
    )


def _bash_result(
    stdout: str, stderr: str, *, generating: bool = True
) -> ToolResultHistoryEntry:
    return ToolResultHistoryEntry(
        **_base("bash-1:result", 3, generating=generating),
        tool_call_id="call-bash",
        name="file_system.bash",
        result={"command": "./build.sh", "stdout": stdout, "stderr": stderr},
    )


def test_a_running_target_bash_call_appends_its_output_as_it_comes() -> None:
    """*Prepare*: A target bash call that writes to stdout, then stderr, then
        stdout again, each step a partial result of the running call.
    *Do*: Apply each partial result, then the final result.
    *Assert*: While it runs, each step appends what the command wrote, in the
        order it wrote it, so clients follow it live; the final result shows
        the whole output.
    """
    # Prepare
    projection = _projection([_bash_call(), _bash_result("", "")])
    partials = [("one\n", ""), ("one\n", "warn\n"), ("one\ntwo\n", "warn\n")]
    shown = [_public(projection, "bash-1")]

    # Do
    for stdout, stderr in partials:
        result = _bash_result(stdout, stderr)
        projection.apply(
            _patched(
                result, [JsonPatchReplaceOperation(path="/result", value=result.result)]
            )[0]
        )
        shown.append(_public(projection, "bash-1"))
    projection.apply(
        HistoryEntryCompletedEvent(
            entry=_bash_result("one\ntwo\n", "warn\n", generating=False)
        )
    )
    final = _public(projection, "bash-1")

    # Assert
    assert [entry["state"]["outputText"] for entry in shown] == [
        "",
        "one\n",
        "one\nwarn\n",
        "one\nwarn\ntwo\n",
    ]
    assert all(entry["state"]["status"] == "running" for entry in shown)
    for before, after in itertools.pairwise(shown[1:]):
        patch = make_json_patch(before, after, append_paths={"/state/outputText"})
        assert [(op.op, op.path) for op in patch if op.path.startswith("/state")] == [
            ("append", "/state/outputText")
        ]
    assert final["state"]["status"] == "completed"
    assert final["state"]["outputText"] == "one\ntwo\nwarn\n"


@pytest.mark.parametrize(
    ("partials", "expected"),
    [
        pytest.param(
            [("start\n", ""), ("start\nfoo", "bar\n")],
            "start\nfoo\nbar\n",
            id="both streams in one partial",
        ),
        pytest.param(
            [("start\nfoo", ""), ("start\nfoo", "bar\n")],
            "start\nfoo\nbar\n",
            id="stderr in the next partial",
        ),
        pytest.param(
            [("", "warn"), ("out\n", "warn")],
            "warn\nout\n",
            id="stdout after unterminated stderr",
        ),
        pytest.param(
            [("foo", ""), ("foobar\n", "")],
            "foobar\n",
            id="one stream continues its line",
        ),
    ],
)
def test_a_running_bash_call_does_not_join_one_streams_unterminated_line_to_the_other(
    partials: list[tuple[str, str]], expected: str
) -> None:
    """*Prepare*: A running target bash call whose partial results end a
        stream's line without a newline, then gain on the other stream.
    *Do*: Apply the partial results.
    *Assert*: The other stream starts on a line of its own, as the settled
        transcript separates them, instead of fabricating ``foobar``; a
        stream that continues its own line is not split.
    """
    # Prepare
    projection = _projection([_bash_call(), _bash_result("", "")])

    # Do
    for stdout, stderr in partials:
        result = _bash_result(stdout, stderr)
        projection.apply(
            _patched(
                result, [JsonPatchReplaceOperation(path="/result", value=result.result)]
            )[0]
        )

    # Assert
    assert _public(projection, "bash-1")["state"]["outputText"] == expected


def test_a_partial_result_that_rewrites_what_was_shown_replaces_it() -> None:
    """*Prepare*: A running target bash call whose second partial result
        rewrites the first one's stdout without shortening it.
    *Do*: Apply both partial results.
    *Assert*: The shown output is the second partial result's, not the first
        one's text with the second one's tail appended.
    """
    # Prepare
    projection = _projection([_bash_call(), _bash_result("", "")])
    partials = [("token=abc\n", ""), ("token=***\nmore\n", "")]

    # Do
    for stdout, stderr in partials:
        result = _bash_result(stdout, stderr)
        projection.apply(
            _patched(
                result, [JsonPatchReplaceOperation(path="/result", value=result.result)]
            )[0]
        )

    # Assert
    assert _public(projection, "bash-1")["state"]["outputText"] == "token=***\nmore\n"


def test_a_partial_result_after_a_read_appends_to_what_the_read_showed() -> None:
    """*Prepare*: A read of a running target bash call that printed to stdout,
        then to stderr.
    *Do*: Apply a partial result where stdout grew.
    *Assert*: The new stdout is appended to what the read showed, as an
        append clients follow live, instead of replacing it with stdout first.
    """
    # Prepare
    projection = _projection([_bash_call(), _bash_result("one\n", "warn\n")])
    before = _public(projection, "bash-1")
    result = _bash_result("one\ntwo\n", "warn\n")

    # Do
    projection.apply(
        _patched(
            result, [JsonPatchReplaceOperation(path="/result", value=result.result)]
        )[0]
    )
    after = _public(projection, "bash-1")

    # Assert
    assert after["state"]["outputText"] == "one\nwarn\ntwo\n"
    patch = make_json_patch(before, after, append_paths={"/state/outputText"})
    assert [(op.op, op.path) for op in patch if op.path.startswith("/state")] == [
        ("append", "/state/outputText")
    ]


def test_a_reset_while_a_bash_call_runs_keeps_the_order_its_output_came_in() -> None:
    """*Prepare*: A running target bash call that printed to stderr, then to
        stdout, as two partial results.
    *Do*: Reset the projection from a read of the call, then apply a partial
        result where stdout grew.
    *Assert*: The read keeps stderr first, as it came, and the next partial
        appends to it.
    """
    # Prepare
    projection = _projection([_bash_call(), _bash_result("", "")])
    for stdout, stderr in [("", "warn\n"), ("out\n", "warn\n")]:
        result = _bash_result(stdout, stderr)
        projection.apply(
            _patched(
                result, [JsonPatchReplaceOperation(path="/result", value=result.result)]
            )[0]
        )

    # Do
    projection.reset([_bash_call(), _bash_result("out\n", "warn\n")])
    after_reset = _public(projection, "bash-1")
    result = _bash_result("out\nmore\n", "warn\n")
    projection.apply(
        _patched(
            result, [JsonPatchReplaceOperation(path="/result", value=result.result)]
        )[0]
    )
    after_partial = _public(projection, "bash-1")

    # Assert
    assert after_reset["state"]["outputText"] == "warn\nout\n"
    assert after_partial["state"]["outputText"] == "warn\nout\nmore\n"


def test_a_read_shows_a_running_target_bash_calls_output_so_far() -> None:
    # Do
    entry = _public(
        _projection([_bash_call(), _bash_result("one\n", "warn\n")]), "bash-1"
    )

    # Assert
    assert entry["state"] == {"status": "running", "outputText": "one\nwarn\n"}


@pytest.mark.parametrize(
    ("level", "details", "expected_code"),
    [
        pytest.param(
            "warning",
            {"code": "tool_schema_not_object", "details": {"tool": "bad_tool"}},
            "tool_schema_not_object",
            id="core warning",
        ),
        pytest.param(
            "error",
            {"code": "request_too_long", "subject": "context"},
            "request_too_long",
            id="error notice",
        ),
    ],
)
def test_runtime_notice_data_extracts_warning_payload(
    level: Literal["info", "warning", "error"],
    details: dict[str, Any],
    expected_code: str,
) -> None:
    entry = NoticeHistoryEntry(
        **_base("notice-runtime-1", 1),
        level=level,
        message="Tool schema is not an object",
        details=details,
    )

    data = runtime_notice_data(entry)

    assert data == {
        "type": "notice",
        "message": "Tool schema is not an object",
        "level": level,
        "code": expected_code,
        "details": details,
    }
    assert _projection([entry]).history == []


@pytest.mark.parametrize(
    ("notice_kind", "details"),
    [
        pytest.param(None, {"kind": "hook", "status": "warning"}, id="hook notice"),
        pytest.param(None, {"kind": "goal", "event": "started"}, id="goal notice"),
        pytest.param(
            "tool_discovery", {"mode": "best_match", "tool_count": 3}, id="tool search"
        ),
        pytest.param(
            None,
            {"id": "n-1", "source": {"type": "process"}, "level": "info"},
            id="notification without code",
        ),
        pytest.param(None, {"code": ""}, id="empty code"),
        pytest.param(None, None, id="no details"),
    ],
)
def test_runtime_notice_data_skips_non_runtime_notices(
    notice_kind: Literal["tool_discovery"] | None, details: dict[str, Any] | None
) -> None:
    entry = NoticeHistoryEntry(
        **_base("notice-other-1", 1),
        level="warning",
        notice_kind=notice_kind,
        message="Other notice",
        details=details,
    )

    assert runtime_notice_data(entry) is None


@pytest.mark.parametrize("entry_kind", ["message", "reasoning"])
@pytest.mark.parametrize(
    ("raw_outcome", "expected"),
    [
        pytest.param(
            {"type": "discarded", "cause": "interrupt"},
            DiscardedGenerationOutcome(type="discarded", cause="interrupt"),
            id="interrupt",
        ),
        pytest.param(
            {"type": "discarded", "cause": "steer"},
            DiscardedGenerationOutcome(type="discarded", cause="steer"),
            id="steer",
        ),
        pytest.param(
            {"type": "discarded", "cause": "retry"},
            DiscardedGenerationOutcome(type="discarded", cause="retry"),
            id="retry",
        ),
        pytest.param(
            {"type": "discarded", "cause": "failure"},
            DiscardedGenerationOutcome(type="discarded", cause="failure"),
            id="failure",
        ),
        pytest.param(
            {"type": "discarded", "cause": "future_cause"},
            DiscardedGenerationOutcome(type="discarded", cause="future_cause"),
            id="unknown cause",
        ),
        pytest.param({"type": "future_type"}, None, id="unknown type"),
    ],
)
def test_entry_outcome_projects_discarded_and_ignores_unknown_types(
    entry_kind: Literal["message", "reasoning"],
    raw_outcome: dict[str, Any],
    expected: DiscardedGenerationOutcome | None,
) -> None:
    outcome = Outcome.model_validate(raw_outcome)
    entry: HistoryEntry = (
        MessageHistoryEntry(
            **_base("msg-1", 1),
            role="assistant",
            content=[TextContentBlock(text="partial")],
            outcome=outcome,
        )
        if entry_kind == "message"
        else ReasoningHistoryEntry(
            **_base("reason-1", 1), text="thinking", outcome=outcome
        )
    )

    projected = _projection([entry]).history

    assert len(projected) == 1
    assert isinstance(projected[0], PublicMessageEntry | PublicReasoningEntry)
    assert projected[0].outcome == expected


@pytest.mark.parametrize("entry_kind", ["message", "reasoning"])
def test_vibe_outcome_annotation_fallback_still_projects_when_entry_outcome_is_none(
    entry_kind: Literal["message", "reasoning"],
) -> None:
    annotations: dict[str, JsonValue] = {
        "vibe.outcome": {"type": "discarded", "cause": "interrupt"}
    }
    entry: HistoryEntry = (
        MessageHistoryEntry(
            **_base("msg-1", 1),
            role="assistant",
            content=[TextContentBlock(text="partial")],
            annotations=annotations,
        )
        if entry_kind == "message"
        else ReasoningHistoryEntry(
            **_base("reason-1", 1), text="thinking", annotations=annotations
        )
    )

    projected = _projection([entry]).history

    assert len(projected) == 1
    assert isinstance(projected[0], PublicMessageEntry | PublicReasoningEntry)
    assert projected[0].outcome == DiscardedGenerationOutcome(
        type="discarded", cause="interrupt"
    )


def test_a_tool_search_notice_shows_as_the_local_runtimes_tool_search_row() -> None:
    """*Prepare*: A user message, then the target runtime's tool search notice.
    *Do*: Project the history.
    *Assert*: The notice shows as the settled ``search_tool_functions`` row the
        local runtime records, answering the user message, without the query.
    """
    # Prepare
    message = MessageHistoryEntry(
        **_base("user-1", 0), role="user", content=[TextContentBlock(text="find it")]
    )
    notice = NoticeHistoryEntry(
        **_base("history:turn-1:tool-discovery:call-1", 1),
        level="info",
        notice_kind="tool_discovery",
        message="Searched for relevant tools",
        details={"mode": "best_match", "tool_count": 3, "connector_notice_count": 1},
    )

    projection = ApiHistoryProjection(SESSION_ID, [ROOT], inputs_from_history=True)

    # Do
    projection.reset([message, notice])
    entry = _public(projection, notice.id)

    # Assert
    assert entry["type"] == "effect"
    assert entry["inputEntryId"] == "user-1"
    assert entry["title"] == "Searching for relevant tools"
    assert entry["detail"]["toolName"] == "search_tool_functions"
    assert entry["detail"]["input"] == {"mode": "best_match"}
    assert entry["detail"]["display"]["settledMessage"] == "for relevant tools"
    assert entry["state"]["status"] == "completed"
    assert entry["state"]["output"] == {
        "mode": "best_match",
        "toolCount": 3,
        "connectorNoticeCount": 1,
    }
    assert entry["state"]["display"]["message"] == "for relevant tools"


_TOOL_NAMES = [
    "ui.ask_user_question",
    "bash",
    "read_file",
    "write_file",
    "edit",
    "run_typescript",
    "todo",
    "vibe.send_to_session",
    "vibe.request_answer",
    "vibe.start_session",
    "agents.spawn",
    "mcp_docs.search",
    "connector_github.list_issues",
    "a_tool_added_later",
]
_SAMPLES_PER_TOOL = 60


def _any_json(rng: random.Random, depth: int = 0) -> JsonValue:
    """A JSON value of any shape, weighted towards the shapes tools take."""
    kind = rng.choice(
        ["null", "bool", "int", "str", "list", "object", "object"]
        if depth < 3
        else ["null", "bool", "int", "str"]
    )
    match kind:
        case "null":
            return None
        case "bool":
            return rng.random() < 0.5
        case "int":
            return rng.choice([-1, 0, 1, 2, 10**12])
        case "str":
            return rng.choice(["", "x", "Ship it?", "/work/src/app.py", "é" * 30])
        case "list":
            return [_any_json(rng, depth + 1) for _ in range(rng.randint(0, 3))]
        case _:
            keys = [
                "questions",
                "question",
                "options",
                "label",
                "footerNote",
                "header",
                "command",
                "path",
                "code",
                "message",
                "content",
                "structured_content",
                "answers",
                "session_id",
                "type",
            ]
            return {
                rng.choice(keys): _any_json(rng, depth + 1)
                for _ in range(rng.randint(0, 4))
            }


def _random_call(rng: random.Random, tool: str, index: int) -> list[HistoryEntry]:
    """A call to ``tool`` with any arguments, and any result the Runtime can
    give back for it, rejected or not.
    """
    call_id = f"call-{index}"
    call = ToolCallHistoryEntry(
        **_base(f"effect-{index}:call", 2 * index),
        tool_call_id=call_id,
        tool_kind="client" if tool.startswith("ui.") else "local",
        name=tool,
        arguments=_any_json(rng),
    )
    rejected = rng.random() < 0.5
    annotations: dict[str, JsonValue] = {}
    if rng.random() < 0.3:
        annotations["vibe.effect"] = _any_json(rng)
    result = ToolResultHistoryEntry(
        **_base(f"effect-{index}:result", 2 * index + 1),
        tool_call_id=call_id,
        name=tool,
        result=None if rejected else _any_json(rng),
        error=(
            ProtocolError(
                code="invalid_tool_call",
                message="tool arguments do not satisfy the declared input schema",
            )
            if rejected
            else None
        ),
        annotations=annotations,
    )
    return [call, result]


@pytest.mark.parametrize("tool", _TOOL_NAMES)
def test_no_call_or_result_fails_a_history_read_or_its_live_events(tool: str) -> None:
    """*Prepare*: Calls to ``tool`` with arbitrary arguments, results and
        annotations, rejected by the Runtime or not.
    *Do*: Reset a projection from all of them, and apply them one by one as the
        events of a live stream.
    *Assert*: Neither raises, both give the same public history, and a call
        the Runtime rejected never shows as a question to the user.
    """
    # Prepare
    rng = random.Random(f"{tool}-totality")
    entries = [
        entry
        for index in range(_SAMPLES_PER_TOOL)
        for entry in _random_call(rng, tool, index)
    ]
    rejected = {
        entry.tool_call_id
        for entry in entries
        if isinstance(entry, ToolResultHistoryEntry) and entry.error is not None
    }

    # Do
    read = _projection(entries).history
    live = ApiHistoryProjection(SESSION_ID, [ROOT])
    live.reset([])
    for entry in entries:
        live.apply(HistoryEntryAddedEvent(entry=entry))

    # Assert
    assert live.history == read
    asked = {
        entry.callback_id for entry in read if isinstance(entry, PublicCallbackEntry)
    }
    assert (
        not {
            _session_api_projection.question_callback_id("turn-1", call_id)
            for call_id in rejected
        }
        & asked
    )


def test_an_entry_that_cannot_be_projected_shows_as_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Turn whose tool call meets a projection that fails, as a
        bug or an entry an older build wrote could make it.
    *Do*: Reset a projection from the Turn, then apply the call's result again
        as a live event.
    *Assert*: Both give the rest of the Turn as before, and the call's place
        holds a warning notice under its ID that names it unreadable.
    """
    # Prepare
    project = _unified_history_projection.project_history_entry

    def failing(value: object, display_roots: Sequence[Path]) -> PublicHistoryEntry:
        if isinstance(value, dict) and value.get("id") == "effect-read":
            raise RuntimeError("a projection bug")
        return project(value, display_roots)

    monkeypatch.setattr(_unified_history_projection, "project_history_entry", failing)
    entries: list[HistoryEntry] = [
        _skill_message(),
        _assistant("Reading", generating=False, updated_at=11),
        _tool_call(),
        _completed_result(),
    ]

    # Do
    projection = _projection(entries)
    read = projection.history
    projection.apply(HistoryEntryCompletedEvent(entry=_completed_result()))

    # Assert
    assert projection.history == read
    assert [entry.id for entry in read][-2:] == ["assistant-1", "effect-read"]
    assert _public(projection, "effect-read") == {
        "type": "notice",
        "id": "effect-read",
        "sessionId": SESSION_ID,
        "turnId": "turn-1",
        "inputEntryId": None,
        "createdAt": 12,
        "updatedAt": 30,
        "generationStatus": "completed",
        "relatedEntryId": None,
        "level": "warning",
        "message": "This entry could not be shown.",
        "detail": {"kind": "unreadable_entry", "entryType": "effect"},
    }


@pytest.mark.parametrize(
    "code", ["invalid_tool_call", "tool_arguments_contract_mismatch"]
)
def test_a_question_call_refused_for_a_key_the_schema_lacks_shows_no_question(
    code: str,
) -> None:
    """*Prepare*: A question call whose questions are well formed but which
        carries a key the tool's schema does not have, so the Runtime refused
        it, though a question request would read it.
    *Do*: Reset a projection from the call and its refusal.
    *Assert*: The history shows the call's effect and no question to the user.
    """
    # Prepare
    entries: list[HistoryEntry] = [
        _question_call().model_copy(
            update={"arguments": {**_QUESTION_REQUEST, "title": "Not in the schema"}}
        ),
        _question_result().model_copy(
            update={
                "result": None,
                "error": ProtocolError(
                    code=code,
                    message="tool arguments do not satisfy the declared input schema",
                ),
            }
        ),
    ]

    # Do
    history = _projection(entries).history

    # Assert
    assert [entry.id for entry in history] == ["effect-question"]


@pytest.mark.asyncio
async def test_a_read_is_stamped_with_the_generation_before_it_begins() -> None:
    """*Prepare*: A transport whose read lets the history generation move on
    (a rewind cuts the history while the read runs).
    *Do*: Read a page.
    *Assert*: The read carries the generation it began in: its positions are
    those of the history before the cut.
    """
    adapter = SimpleNamespace(history_generation=3)
    path = cast(Any, SimpleNamespace(_adapter=adapter))

    async def read_with_extensions(_params: Any) -> Any:
        adapter.history_generation += 1
        return SessionReadResponse.model_construct(state=None, last_event_id="e"), None

    path.commands = SimpleNamespace(
        transport=SimpleNamespace(read_with_extensions=read_with_extensions)
    )

    read, _ = await SessionApiPath._read_page(path, SESSION_ID, 10)

    assert isinstance(read, StampedRead)
    assert read.history_epoch == 3


def test_older_cursor_for_a_lone_tool_result_window_uses_its_oldest_index() -> None:
    projection = _projection([
        ToolResultHistoryEntry(
            **_base("result-lone", 12),
            tool_call_id="missing-call",
            name="read_file",
            result="ok",
        )
    ])
    assert projection.held_entries == []
    path = _path_holding(projection)

    cursor = resolve_cursor(
        SessionApiPath.older_cursor(path, path._states[SESSION_ID], None) or "",
        session_id=SESSION_ID,
        epoch=3,
    )

    assert cursor is not None
    assert cursor.entry_index == 12
    assert not cursor.include_anchor
