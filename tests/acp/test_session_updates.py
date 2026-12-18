from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict

from acp.schema import (
    AgentMessageChunk,
    AgentPlanUpdate,
    AgentThoughtChunk,
    ContentToolCallContent,
    FileEditToolCallContent,
    SessionInfoUpdate,
    TextContentBlock as AcpTextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    UserMessageChunk,
)
import pytest

from vibe.acp._schema import ToolCallContentVariant
from vibe.acp.session_updates import (
    _TOOL_KINDS,
    replay_history_entry,
    replay_session_updates,
    session_updates_for_event,
)
from vibe.acp.user_display_content import USER_DISPLAY_CONTENT_META_KEY
from vibe.app_server.events import (
    HistoryEntryAdded,
    HistoryEntryUpdated,
    SessionUpdated,
)
from vibe.app_server.models import (
    CompletedEffectState,
    EffectCallDisplay,
    EffectResultDisplay,
    FailedEffectState,
    FileEditEffectBatchInput,
    FileEditEffectChange,
    FileEditEffectDetail,
    FileEditEffectInput,
    FileEditEffectOccurrence,
    FileEditEffectOutput,
    FileReadEffectDetail,
    FileReadEffectInput,
    FileReadEffectOutput,
    FileSearchEffectDetail,
    FileSearchEffectInput,
    FileSearchEffectMatch,
    FileSearchEffectOutput,
    FileWriteEffectDetail,
    FileWriteEffectInput,
    HookNoticeDetail,
    HookScope,
    HookSeverity,
    IdleSessionStatus,
    JsonPatchOperation,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicError,
    PublicMessageEntry,
    PublicNoticeEntry,
    PublicReasoningEntry,
    PublicSession,
    PublicSessionState,
    RunningEffectState,
    SessionTitleUpdatedNoticeDetail,
    ShellEffectDetail,
    ShellEffectInput,
    ShellEffectOutput,
    SkillEffectDetail,
    SkillEffectInput,
    SkillEffectOutput,
    SubagentEffectDetail,
    SubagentEffectInput,
    SubagentEffectOutput,
    TextContentBlock,
    TodoEffectDetail,
    TodoEffectInput,
    UserDisplayContent,
    WebFetchEffectDetail,
    WebFetchEffectInput,
    WebFetchEffectOutput,
    WebSearchEffectDetail,
    WebSearchEffectInput,
    WebSearchEffectOutput,
    WebSearchEffectSource,
)
from vibe.utils.tool_presentation import ToolEffectKind

type FileEffectDetail = (
    FileEditEffectDetail | FileWriteEffectDetail | FileReadEffectDetail
)


class _EntryFields(TypedDict):
    id: str
    session_id: str
    turn_id: str
    created_at: int
    updated_at: int
    generation_status: PublicEntryGenerationStatus


def _entry_fields(entry_id: str, status: PublicEntryGenerationStatus) -> _EntryFields:
    return {
        "id": entry_id,
        "session_id": "session-1",
        "turn_id": "turn-1",
        "created_at": 1_000,
        "updated_at": 2_000,
        "generation_status": status,
    }


def _display(summary: str = "Running tool") -> EffectCallDisplay:
    return EffectCallDisplay(
        summary=summary, content="Call details", status_text="Running"
    )


def _session(title: str | None, updated_at: int, preview: str = "") -> PublicSession:
    return PublicSession(
        id="session-1",
        title=title,
        preview=preview,
        status=IdleSessionStatus(),
        created_at=1_000,
        updated_at=updated_at,
    )


def test_replays_public_messages_and_reasoning_with_stable_entry_ids() -> None:
    user = PublicMessageEntry(
        **_entry_fields("message-user", PublicEntryGenerationStatus.COMPLETED),
        role="user",
        content=[TextContentBlock(text="hello")],
    )
    assistant = PublicMessageEntry(
        **_entry_fields("message-agent", PublicEntryGenerationStatus.COMPLETED),
        role="assistant",
        content=[TextContentBlock(text="hi")],
    )
    reasoning = PublicReasoningEntry(
        **_entry_fields("reasoning-1", PublicEntryGenerationStatus.COMPLETED),
        text="thinking",
    )

    user_update = replay_history_entry(user)[0]
    assistant_update = replay_history_entry(assistant)[0]
    reasoning_update = replay_history_entry(reasoning)[0]

    assert isinstance(user_update, UserMessageChunk)
    assert user_update.message_id == "message-user"
    assert isinstance(assistant_update, AgentMessageChunk)
    assert assistant_update.message_id == "message-agent"
    assert isinstance(reasoning_update, AgentThoughtChunk)
    assert reasoning_update.message_id == "reasoning-1"


def test_user_message_stamps_display_snapshot_on_each_chunk() -> None:
    display = UserDisplayContent(
        version="1.0.0",
        host="vibe-vscode",
        content=[
            {"type": "text", "text": "What is this file?"},
            {"type": "workspace_mention", "kind": "file", "name": "utils.ts"},
        ],
    )
    user = PublicMessageEntry(
        **_entry_fields("message-user", PublicEntryGenerationStatus.COMPLETED),
        role="user",
        content=[
            TextContentBlock(text="What is this file?"),
            TextContentBlock(text="utils.ts contents"),
        ],
        user_display_content=display,
    )

    updates = replay_history_entry(user)

    # One chunk per content block; each carries the whole-message snapshot, which
    # the webview treats as a replace so the bubble is not duplicated.
    assert len(updates) == 2
    expected_meta = display.model_dump(mode="json", by_alias=True)
    for chunk in updates:
        assert isinstance(chunk, UserMessageChunk)
        assert chunk.field_meta is not None
        assert chunk.field_meta[USER_DISPLAY_CONTENT_META_KEY] == expected_meta


def test_live_message_and_reasoning_updates_emit_only_appended_text() -> None:
    previous_message = PublicMessageEntry(
        **_entry_fields("message-1", PublicEntryGenerationStatus.IN_PROGRESS),
        role="assistant",
        content=[TextContentBlock(text="hell")],
    )
    message = previous_message.model_copy(
        update={"content": [TextContentBlock(text="hello")], "updated_at": 3_000}
    )
    previous_reasoning = PublicReasoningEntry(
        **_entry_fields("reasoning-1", PublicEntryGenerationStatus.IN_PROGRESS),
        text="think",
    )
    reasoning = previous_reasoning.model_copy(
        update={"text": "thinking", "updated_at": 3_000}
    )

    message_updates = session_updates_for_event(
        HistoryEntryUpdated(
            previous=previous_message,
            entry=message,
            patch=[JsonPatchOperation(op="append", path="/content/0/text", value="o")],
        )
    )
    reasoning_updates = session_updates_for_event(
        HistoryEntryUpdated(
            previous=previous_reasoning,
            entry=reasoning,
            patch=[JsonPatchOperation(op="append", path="/text", value="ing")],
        )
    )

    message_update = message_updates[0]
    reasoning_update = reasoning_updates[0]
    assert isinstance(message_update, AgentMessageChunk)
    assert isinstance(message_update.content, AcpTextContentBlock)
    assert message_update.content.text == "o"
    assert isinstance(reasoning_update, AgentThoughtChunk)
    assert isinstance(reasoning_update.content, AcpTextContentBlock)
    assert reasoning_update.content.text == "ing"


def test_effect_projection_uses_semantic_kind_for_arbitrary_tool_names() -> None:
    running = PublicEffectEntry(
        **_entry_fields("effect-1", PublicEntryGenerationStatus.IN_PROGRESS),
        title="Read file",
        detail=FileReadEffectDetail(
            tool_name="plugin__read_anything",
            input=FileReadEffectInput(file_path="src/main.py", offset=10, limit=20),
            display=_display("Reading src/main.py"),
        ),
        state=RunningEffectState(output_text="first"),
    )
    completed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": CompletedEffectState(
                output=FileReadEffectOutput(
                    file_path="src/main.py",
                    content="contents",
                    num_lines=2,
                    start_line=10,
                    requested_offset=10,
                    requested_limit=20,
                    total_lines=11,
                ).model_dump(mode="json", by_alias=True),
                output_text="first second",
                duration_ms=12,
                display=EffectResultDisplay(success=True, message="Read 2 lines"),
            ),
        }
    )

    start = replay_history_entry(running)[0]
    progress_updates = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=completed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )
    progress = progress_updates[0]

    assert isinstance(start, ToolCallStart)
    assert start.tool_call_id == "effect-1"
    assert start.kind == "read"
    assert start.raw_input == {"filePath": "src/main.py", "offset": 10, "limit": 20}
    assert start.locations is not None
    assert start.locations[0].field_meta == {
        "type": "file_range",
        "offset": 10,
        "limit": 20,
    }

    assert isinstance(progress, ToolCallProgress)
    assert progress.tool_call_id == "effect-1"
    assert progress.status == "completed"
    assert progress.raw_output == {
        "filePath": "src/main.py",
        "content": "contents",
        "numLines": 2,
        "startLine": 10,
        "requestedOffset": 10,
        "requestedLimit": 20,
        "totalLines": 11,
        "wasTruncated": False,
    }
    assert progress.field_meta == {
        "tool_name": "plugin__read_anything",
        "effect_kind": "file_read",
    }
    assert progress.content is not None
    texts = _content_texts(progress.content)
    assert texts == [" second", "Read 2 lines"]


def _content_texts(content: Sequence[ToolCallContentVariant]) -> list[str]:
    return [
        item.content.text
        for item in content
        if isinstance(item, ContentToolCallContent)
        and isinstance(item.content, AcpTextContentBlock)
    ]


def _shell_completion(
    entry_id: str, *, streamed: str, stdout: str, truncated: bool = False
) -> tuple[PublicEffectEntry, PublicEffectEntry]:
    running = PublicEffectEntry(
        **_entry_fields(entry_id, PublicEntryGenerationStatus.IN_PROGRESS),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="ls"),
            display=_display("bash: ls"),
        ),
        state=RunningEffectState(output_text=streamed),
    )
    completed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": CompletedEffectState(
                output=ShellEffectOutput(
                    stdout=stdout, stderr="", truncated=truncated
                ).model_dump(mode="json", by_alias=True),
                output_text=streamed,
                display=EffectResultDisplay(success=True, verb="Ran", message="ls"),
            ),
        }
    )
    return running, completed


def test_replayed_shell_effect_does_not_repeat_arrival_ordered_output() -> None:
    streamed = "step 1\nwarning: slow\nstep 2\n"
    completed = PublicEffectEntry(
        **_entry_fields("shell-12", PublicEntryGenerationStatus.COMPLETED),
        title="shell",
        detail=ShellEffectDetail(
            tool_name="shell",
            input=ShellEffectInput(command="build"),
            display=_display("shell: build"),
        ),
        state=CompletedEffectState(
            output=ShellEffectOutput(
                stdout="step 1\nstep 2\n", stderr="warning: slow\n", output=streamed
            ).model_dump(mode="json", by_alias=True),
            output_text=streamed,
            display=EffectResultDisplay(success=True, verb="Ran", message="build"),
        ),
    )

    start = replay_history_entry(completed)[0]

    assert isinstance(start, ToolCallStart)
    assert start.content is not None
    assert _content_texts(start.content) == [streamed]


def test_shell_effect_flags_output_the_tool_had_to_truncate() -> None:
    running, completed = _shell_completion(
        "shell-10", streamed="capped", stdout="capped", truncated=True
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=completed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.field_meta is not None
    assert progress.field_meta["output_truncated"] is True


def test_shell_effect_does_not_flag_output_that_fitted() -> None:
    running, completed = _shell_completion("shell-11", streamed="short", stdout="short")

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=completed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.field_meta is not None
    assert "output_truncated" not in progress.field_meta


def test_shell_effect_streams_output_without_a_result_trailer() -> None:
    running = PublicEffectEntry(
        **_entry_fields("shell-1", PublicEntryGenerationStatus.IN_PROGRESS),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="git_bash",
            input=ShellEffectInput(command="npm test"),
            display=_display("bash: npm test"),
        ),
        state=RunningEffectState(output_text="first"),
    )
    completed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": CompletedEffectState(
                output=ShellEffectOutput(stdout="first second", stderr="").model_dump(
                    mode="json", by_alias=True
                ),
                output_text="first second",
                display=EffectResultDisplay(
                    success=True, verb="Ran", message="npm test"
                ),
            ),
        }
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=completed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.kind == "execute"
    assert progress.status == "completed"
    assert progress.content is not None
    texts = _content_texts(progress.content)
    assert texts == [" second"]


def test_shell_effect_whose_result_reorders_its_streams_is_not_shown_twice() -> None:
    streamed = "out1\nerr1\nout2\n"
    running = PublicEffectEntry(
        **_entry_fields("shell-13", PublicEntryGenerationStatus.IN_PROGRESS),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="build"),
            display=_display("bash: build"),
        ),
        state=RunningEffectState(output_text=streamed),
    )
    completed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": CompletedEffectState(
                output=ShellEffectOutput(
                    stdout="out1\nout2\n", stderr="err1\n"
                ).model_dump(mode="json", by_alias=True),
                output_text="out1\nout2\nerr1\n",
                display=EffectResultDisplay(success=True, verb="Ran", message="build"),
            ),
        }
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=completed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.status == "completed"
    assert _content_texts(progress.content or []) == []
    assert progress.raw_output is not None


def test_running_shell_effect_whose_output_starts_over_is_not_shown_twice() -> None:
    running = PublicEffectEntry(
        **_entry_fields("shell-14", PublicEntryGenerationStatus.IN_PROGRESS),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="build"),
            display=_display("bash: build"),
        ),
        state=RunningEffectState(output_text="attempt 1\n"),
    )
    restarted = running.model_copy(
        update={"updated_at": 3_000, "state": RunningEffectState(output_text="retry\n")}
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=restarted,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.status == "in_progress"
    assert _content_texts(progress.content or []) == []


def test_completed_shell_effect_adds_no_result_trailer() -> None:
    running, completed = _shell_completion(
        "shell-5", streamed="first second", stdout="first second"
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=completed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.content is None


def test_non_streaming_shell_effect_surfaces_its_result_output_once() -> None:
    running = PublicEffectEntry(
        **_entry_fields("shell-3", PublicEntryGenerationStatus.IN_PROGRESS),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="ls"),
            display=_display("bash: ls"),
        ),
        state=RunningEffectState(output_text=""),
    )
    completed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": CompletedEffectState(
                output=ShellEffectOutput(stdout="src\n", stderr="warn\n").model_dump(
                    mode="json", by_alias=True
                ),
                # The projection recovers the transcript a tool never streamed.
                output_text="src\nwarn\n",
                display=EffectResultDisplay(success=True, verb="Ran", message="ls"),
            ),
        }
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=completed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.content is not None
    texts = _content_texts(progress.content)
    assert texts == ["src\nwarn\n"]


def test_replayed_shell_effect_sends_the_whole_output_once() -> None:
    completed = PublicEffectEntry(
        **_entry_fields("shell-8", PublicEntryGenerationStatus.COMPLETED),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="ls"),
            display=_display("bash: ls"),
        ),
        state=CompletedEffectState(
            output=ShellEffectOutput(stdout="first second", stderr="").model_dump(
                mode="json", by_alias=True
            ),
            output_text="first second",
            display=EffectResultDisplay(success=True, verb="Ran", message="ls"),
        ),
    )

    start = replay_history_entry(completed)[0]

    assert isinstance(start, ToolCallStart)
    assert start.content is not None
    assert _content_texts(start.content) == ["first second"]


def test_failed_shell_effect_keeps_the_error_alongside_the_streamed_output() -> None:
    running = PublicEffectEntry(
        **_entry_fields("shell-2", PublicEntryGenerationStatus.IN_PROGRESS),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="false"),
            display=_display("bash: false"),
        ),
        state=RunningEffectState(output_text="boom"),
    )
    failed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": FailedEffectState(
                error=PublicError(message="Command failed: 'false'\nReturn code: 1"),
                output_text="boom",
                display=EffectResultDisplay(
                    success=False, message="Command failed: 'false'\nReturn code: 1"
                ),
            ),
        }
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=failed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.status == "failed"
    assert progress.content is not None
    texts = _content_texts(progress.content)
    assert texts == ["Command failed: 'false'\nReturn code: 1"]


def test_failed_shell_effect_reports_the_reason_the_tool_chose_to_display() -> None:
    streamed = "boom\nbang\n"
    running = PublicEffectEntry(
        **_entry_fields("shell-8", PublicEntryGenerationStatus.IN_PROGRESS),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="make"),
            display=_display("bash: make"),
        ),
        state=RunningEffectState(output_text=streamed),
    )
    # The tool displays the reason only; the model-facing error repeats the output.
    reason = "Command failed: 'make'\nReturn code: 2"
    failed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": FailedEffectState(
                error=PublicError(message=f"{reason}\n\nOutput:\n{streamed}"),
                output_text=streamed,
                display=EffectResultDisplay(success=False, message=reason),
            ),
        }
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=failed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.status == "failed"
    assert progress.content is not None
    texts = _content_texts(progress.content)
    assert texts == ["Command failed: 'make'\nReturn code: 2"]


def test_failed_shell_effect_without_streamed_output_keeps_the_error_text() -> None:
    running = PublicEffectEntry(
        **_entry_fields("shell-4", PublicEntryGenerationStatus.IN_PROGRESS),
        title="bash",
        detail=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="false"),
            display=_display("bash: false"),
        ),
        state=RunningEffectState(output_text=""),
    )
    failed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": FailedEffectState(
                error=PublicError(message="Command failed: 'false'"),
                output_text="",
                display=EffectResultDisplay(
                    success=False, message="Command failed: 'false'"
                ),
            ),
        }
    )

    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=failed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    assert isinstance(progress, ToolCallProgress)
    assert progress.content is not None
    texts = _content_texts(progress.content)
    assert texts == ["Command failed: 'false'"]


_FAILED_FILE_EFFECTS: list[tuple[FileEffectDetail, str]] = [
    (
        FileEditEffectDetail(
            tool_name="search_replace",
            input=FileEditEffectInput(
                file_path="app.py", old_string="old", new_string="new"
            ),
            display=_display("Editing app.py"),
        ),
        "Search text not found in app.py",
    ),
    (
        FileWriteEffectDetail(
            tool_name="write_file",
            input=FileWriteEffectInput(file_path="app.py", content="new"),
            display=_display("Writing app.py"),
        ),
        "File app.py already exists",
    ),
    (
        FileReadEffectDetail(
            tool_name="read_file",
            input=FileReadEffectInput(file_path="app.py"),
            display=_display("Reading app.py"),
        ),
        "File not found: app.py",
    ),
]
_FAILED_FILE_EFFECT_IDS = ["search_replace", "write_file", "read_file"]


@pytest.mark.parametrize(
    ("detail", "error"), _FAILED_FILE_EFFECTS, ids=_FAILED_FILE_EFFECT_IDS
)
def test_failed_file_effect_reports_its_error_on_the_file(
    detail: FileEffectDetail, error: str
) -> None:
    running = PublicEffectEntry(
        **_entry_fields("file-1", PublicEntryGenerationStatus.IN_PROGRESS),
        title=detail.tool_name,
        detail=detail,
        state=RunningEffectState(),
    )
    failed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "updated_at": 3_000,
            "state": FailedEffectState(
                error=PublicError(message=error),
                display=EffectResultDisplay(success=False, message=error),
            ),
        }
    )

    start = replay_history_entry(running)[0]
    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=running,
            entry=failed,
            patch=[JsonPatchOperation(op="replace", path="/state", value=None)],
        )
    )[0]

    file_path = str(Path("app.py").resolve())
    assert isinstance(start, ToolCallStart)
    assert start.locations is not None
    assert [location.path for location in start.locations] == [file_path]
    assert isinstance(progress, ToolCallProgress)
    assert progress.status == "failed"
    assert progress.content is not None
    assert _content_texts(progress.content) == [error]
    assert progress.locations is not None
    assert [location.path for location in progress.locations] == [file_path]


@pytest.mark.parametrize(
    ("detail", "error"), _FAILED_FILE_EFFECTS, ids=_FAILED_FILE_EFFECT_IDS
)
def test_replayed_failed_file_effect_shows_its_error_once(
    detail: FileEffectDetail, error: str
) -> None:
    # A session loaded from history keeps the tool's error as its output too.
    failed = PublicEffectEntry(
        **_entry_fields("file-2", PublicEntryGenerationStatus.COMPLETED),
        title=detail.tool_name,
        detail=detail,
        state=FailedEffectState(
            error=PublicError(message=error),
            output_text=error,
            display=EffectResultDisplay(success=False, message=error),
        ),
    )

    start = replay_history_entry(failed)[0]

    assert isinstance(start, ToolCallStart)
    assert start.status == "failed"
    assert start.content is not None
    assert _content_texts(start.content) == [error]


def test_file_effects_and_todos_keep_rich_acp_semantics() -> None:
    edit = PublicEffectEntry(
        **_entry_fields("edit-effect", PublicEntryGenerationStatus.COMPLETED),
        title="Edit",
        detail=FileEditEffectDetail(
            tool_name="arbitrary_edit_provider",
            input=FileEditEffectInput(
                file_path="app.py", old_string="old", new_string="new"
            ),
            display=_display("Editing app.py"),
        ),
        state=CompletedEffectState(
            output={"file": "app.py", "oldString": "old", "newString": "new"},
            display=EffectResultDisplay(success=True, message="Edited app.py"),
        ),
    )
    todo = PublicEffectEntry(
        **_entry_fields("todo-effect", PublicEntryGenerationStatus.COMPLETED),
        title="Todos",
        detail=TodoEffectDetail(
            tool_name="any_todo_tool",
            input=TodoEffectInput(action="replace"),
            display=_display("Updating todos"),
        ),
        state=CompletedEffectState(
            output={
                "todos": [
                    {
                        "id": "implement",
                        "content": "Implement",
                        "status": "in_progress",
                        "priority": "high",
                    },
                    {
                        "id": "old",
                        "content": "Old",
                        "status": "cancelled",
                        "priority": "low",
                    },
                ]
            },
            display=EffectResultDisplay(success=True, message="Updated todos"),
        ),
    )

    edit_update = replay_history_entry(edit)[0]
    todo_updates = replay_history_entry(todo)

    assert isinstance(edit_update, ToolCallStart)
    assert edit_update.content is not None
    assert isinstance(edit_update.content[0], FileEditToolCallContent)
    assert edit_update.content[0].path == "app.py"
    assert edit_update.locations is not None
    assert edit_update.locations[0].path == str(Path("app.py").resolve())
    assert edit_update.field_meta is not None
    assert edit_update.field_meta["tool_name"] == "arbitrary_edit_provider"

    assert isinstance(todo_updates[0], ToolCallStart)
    assert todo_updates[0].tool_call_id == "todo-effect"
    assert isinstance(todo_updates[1], AgentPlanUpdate)
    assert todo_updates[1].field_meta == {"effect_entry_id": "todo-effect"}
    assert [entry.content for entry in todo_updates[1].entries] == ["Implement"]


def test_batched_file_edit_emits_ordered_call_and_result_diffs() -> None:
    running = PublicEffectEntry(
        **_entry_fields("batch-edit", PublicEntryGenerationStatus.IN_PROGRESS),
        title="Edit",
        detail=FileEditEffectDetail(
            tool_name="file_system.edit",
            input=FileEditEffectBatchInput(
                file_path="app.py",
                changes=[
                    FileEditEffectChange(old_string="one", new_string="two"),
                    FileEditEffectChange(old_string="two", new_string="three"),
                ],
            ),
            display=_display("Editing app.py"),
        ),
        state=RunningEffectState(),
    )
    completed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "state": CompletedEffectState(
                output=FileEditEffectOutput(
                    file="/workspace/app.py",
                    occurrences=[
                        FileEditEffectOccurrence(
                            start_line=1, old_text="one", new_text="two"
                        ),
                        FileEditEffectOccurrence(
                            start_line=1, old_text="two", new_text="three"
                        ),
                    ],
                ).model_dump(mode="json", by_alias=True),
                display=EffectResultDisplay(success=True, message="Edited app.py"),
            ),
        }
    )

    call = replay_history_entry(running)[0]
    result = replay_history_entry(completed)[0]

    assert isinstance(call, ToolCallStart)
    assert call.field_meta is not None
    assert call.field_meta["tool_name"] == "edit"
    assert call.content is not None
    assert [
        item.old_text
        for item in call.content
        if isinstance(item, FileEditToolCallContent)
    ] == ["one", "two"]
    assert isinstance(result, ToolCallStart)
    assert result.field_meta is not None
    assert result.field_meta["tool_name"] == "edit"
    assert result.content is not None
    assert [
        (item.path, item.old_text, item.new_text)
        for item in result.content
        if isinstance(item, FileEditToolCallContent)
    ] == [("/workspace/app.py", "one", "two"), ("/workspace/app.py", "two", "three")]


def test_file_search_projects_query_and_result_match_locations() -> None:
    running = PublicEffectEntry(
        **_entry_fields("search-effect", PublicEntryGenerationStatus.IN_PROGRESS),
        title="Search",
        detail=FileSearchEffectDetail(
            tool_name="extension_search",
            input=FileSearchEffectInput(pattern="TODO", path="src"),
            display=_display("Searching"),
        ),
        state=RunningEffectState(),
    )
    completed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "state": CompletedEffectState(
                output=FileSearchEffectOutput(
                    matches="src/a.py:10:TODO\nsrc/b.py:20:TODO",
                    match_count=2,
                    was_truncated=False,
                    parsed_matches=[
                        FileSearchEffectMatch(
                            path=str(Path("src/a.py").resolve()), line=10
                        ),
                        FileSearchEffectMatch(
                            path=str(Path("src/b.py").resolve()), line=20
                        ),
                    ],
                ).model_dump(mode="json", by_alias=True),
                display=EffectResultDisplay(success=True, message="Found 2 matches"),
            ),
        }
    )

    call = replay_history_entry(running)[0]
    result = replay_history_entry(completed)[0]

    assert isinstance(call, ToolCallStart)
    assert call.kind == "search"
    assert call.locations is None
    assert call.field_meta == {
        "tool_name": "extension_search",
        "effect_kind": "file_search",
        "query": "TODO",
        "search_path": str(Path("src").resolve()),
    }
    assert isinstance(result, ToolCallStart)
    assert result.locations is not None
    assert [(location.path, location.line) for location in result.locations] == [
        (str(Path("src/a.py").resolve()), 10),
        (str(Path("src/b.py").resolve()), 20),
    ]


_INVALID_PATH = "app\x00.py"


@pytest.mark.parametrize(
    "detail",
    [
        FileEditEffectDetail(
            tool_name="edit",
            input=FileEditEffectInput(
                file_path=_INVALID_PATH, old_string="old", new_string="new"
            ),
            display=_display(),
        ),
        FileWriteEffectDetail(
            tool_name="write_file",
            input=FileWriteEffectInput(file_path=_INVALID_PATH, content="new"),
            display=_display(),
        ),
        FileReadEffectDetail(
            tool_name="read_file",
            input=FileReadEffectInput(file_path=_INVALID_PATH),
            display=_display(),
        ),
    ],
    ids=["edit", "write_file", "read_file"],
)
def test_file_effect_with_an_invalid_path_has_no_location(
    detail: FileEffectDetail,
) -> None:
    running = PublicEffectEntry(
        **_entry_fields("file-invalid", PublicEntryGenerationStatus.IN_PROGRESS),
        title=detail.tool_name,
        detail=detail,
        state=RunningEffectState(),
    )

    start = replay_history_entry(running)[0]

    assert isinstance(start, ToolCallStart)
    assert start.locations is None


def test_file_search_with_an_invalid_path_keeps_the_raw_search_path() -> None:
    running = PublicEffectEntry(
        **_entry_fields("search-invalid", PublicEntryGenerationStatus.IN_PROGRESS),
        title="Search",
        detail=FileSearchEffectDetail(
            tool_name="grep",
            input=FileSearchEffectInput(pattern="TODO", path=_INVALID_PATH),
            display=_display(),
        ),
        state=RunningEffectState(),
    )

    start = replay_history_entry(running)[0]

    assert isinstance(start, ToolCallStart)
    assert start.field_meta is not None
    assert start.field_meta["search_path"] == _INVALID_PATH


def test_file_effect_inside_a_symlink_loop_has_no_location(tmp_path: Path) -> None:
    try:
        (tmp_path / "a").symlink_to(tmp_path / "b")
        (tmp_path / "b").symlink_to(tmp_path / "a")
    except OSError:
        pytest.skip("symlinks are unavailable")
    running = PublicEffectEntry(
        **_entry_fields("file-loop", PublicEntryGenerationStatus.IN_PROGRESS),
        title="read_file",
        detail=FileReadEffectDetail(
            tool_name="read_file",
            input=FileReadEffectInput(file_path=str(tmp_path / "a" / "app.py")),
            display=_display(),
        ),
        state=RunningEffectState(),
    )

    start = replay_history_entry(running)[0]

    assert isinstance(start, ToolCallStart)
    assert start.locations is None


def test_file_read_locations_describe_the_actual_range() -> None:
    whole_file = PublicEffectEntry(
        **_entry_fields("read-whole", PublicEntryGenerationStatus.IN_PROGRESS),
        title="Read",
        detail=FileReadEffectDetail(
            tool_name="extension_read",
            input=FileReadEffectInput(file_path="README.md"),
            display=_display("Reading"),
        ),
        state=RunningEffectState(),
    )
    bounded = whole_file.model_copy(
        update={
            "id": "read-bounded",
            "detail": whole_file.detail.model_copy(
                update={
                    "input": FileReadEffectInput(
                        file_path="README.md", offset=10, limit=50
                    )
                }
            ),
        }
    )
    truncated = bounded.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "state": CompletedEffectState(
                output=FileReadEffectOutput(
                    file_path="README.md",
                    content="content",
                    num_lines=3,
                    start_line=10,
                    requested_offset=10,
                    requested_limit=50,
                    total_lines=12,
                    was_truncated=True,
                ).model_dump(mode="json", by_alias=True),
                display=EffectResultDisplay(success=True, message="Read 3 lines"),
            ),
        }
    )
    unbounded = whole_file.model_copy(
        update={
            "id": "read-unbounded",
            "detail": whole_file.detail.model_copy(
                update={
                    "input": FileReadEffectInput(
                        file_path="README.md", offset=5, limit=None
                    )
                }
            ),
        }
    )

    whole_location = replay_history_entry(whole_file)[0].locations
    bounded_location = replay_history_entry(bounded)[0].locations
    unbounded_location = replay_history_entry(unbounded)[0].locations
    result_location = replay_history_entry(truncated)[0].locations

    assert whole_location is not None
    assert whole_location[0].line is None
    assert whole_location[0].field_meta == {"type": "file"}
    assert bounded_location is not None
    assert bounded_location[0].field_meta == {
        "type": "file_range",
        "offset": 10,
        "limit": 50,
    }
    assert unbounded_location is not None
    assert unbounded_location[0].field_meta == {
        "type": "file_range",
        "offset": 5,
        "limit": None,
    }
    assert result_location is not None
    assert result_location[0].field_meta == {
        "type": "file_range",
        "offset": 10,
        "limit": 3,
    }


def test_web_effects_project_urls_and_query_metadata() -> None:
    search = PublicEffectEntry(
        **_entry_fields("web-search", PublicEntryGenerationStatus.COMPLETED),
        title="Search web",
        detail=WebSearchEffectDetail(
            tool_name="extension_web_search",
            input=WebSearchEffectInput(query="python async"),
            display=_display("Searching the web"),
        ),
        state=CompletedEffectState(
            output=WebSearchEffectOutput(
                query="python async",
                answer="Use asyncio",
                sources=[
                    WebSearchEffectSource(
                        title="Python docs", url="https://docs.python.org"
                    )
                ],
            ).model_dump(mode="json", by_alias=True),
            display=EffectResultDisplay(success=True, message="Found 1 source"),
        ),
    )
    fetch_call = PublicEffectEntry(
        **_entry_fields("web-fetch", PublicEntryGenerationStatus.IN_PROGRESS),
        title="Fetch",
        detail=WebFetchEffectDetail(
            tool_name="extension_web_fetch",
            input=WebFetchEffectInput(url="example.com/page"),
            display=_display("Fetching"),
        ),
        state=RunningEffectState(),
    )
    fetch_result = fetch_call.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "state": CompletedEffectState(
                output=WebFetchEffectOutput(
                    url="https://example.com/page",
                    content="hello world",
                    content_type="text/html",
                    was_truncated=True,
                ).model_dump(mode="json", by_alias=True),
                display=EffectResultDisplay(success=True, message="Fetched page"),
            ),
        }
    )

    search_update = replay_history_entry(search)[0]
    fetch_call_update = replay_history_entry(fetch_call)[0]
    fetch_result_update = replay_history_entry(fetch_result)[0]

    assert search_update.field_meta == {
        "tool_name": "extension_web_search",
        "effect_kind": "web_search",
        "query": "python async",
    }
    assert search_update.locations is not None
    assert search_update.locations[0].path == "https://docs.python.org"
    assert search_update.locations[0].field_meta == {
        "type": "url",
        "title": "Python docs",
    }
    assert fetch_call_update.locations is not None
    assert fetch_call_update.locations[0].path == "https://example.com/page"
    assert fetch_result_update.locations is not None
    assert fetch_result_update.locations[0].field_meta == {
        "type": "url",
        "char_count": 11,
        "truncated": True,
    }


def test_skill_effect_projects_name_and_directory_without_name_dispatch() -> None:
    running = PublicEffectEntry(
        **_entry_fields("skill-effect", PublicEntryGenerationStatus.IN_PROGRESS),
        title="Skill",
        detail=SkillEffectDetail(
            tool_name="extension_skill_loader",
            input=SkillEffectInput(name="debug"),
            display=_display("Loading skill"),
        ),
        state=RunningEffectState(),
    )
    completed = running.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "state": CompletedEffectState(
                output=SkillEffectOutput(
                    name="debug", content="instructions", skill_dir="skills/debug"
                ).model_dump(mode="json", by_alias=True),
                display=EffectResultDisplay(success=True, message="Loaded skill"),
            ),
        }
    )

    call = replay_history_entry(running)[0]
    result = replay_history_entry(completed)[0]

    assert call.kind == "read"
    assert call.field_meta == {
        "tool_name": "extension_skill_loader",
        "effect_kind": "skill",
        "skill_name": "debug",
    }
    assert result.locations is not None
    assert result.locations[0].path == str(Path("skills/debug").resolve())


def test_interrupted_subagent_is_failed_and_keeps_task_metadata() -> None:
    entry = PublicEffectEntry(
        **_entry_fields("subagent-effect", PublicEntryGenerationStatus.COMPLETED),
        title="Subagent",
        detail=SubagentEffectDetail(
            tool_name="extension_delegate",
            input=SubagentEffectInput(task="Explore", agent="explore"),
            child_session_id="child-1",
            agent_name="explore",
            display=_display("Running subagent"),
        ),
        state=CompletedEffectState(
            output=SubagentEffectOutput(
                response="Interrupted", turns_used=2, completed=False
            ).model_dump(mode="json", by_alias=True),
            display=EffectResultDisplay(
                success=False, message="Agent interrupted after 2 turns"
            ),
        ),
    )

    update = replay_history_entry(entry)[0]

    assert update.status == "failed"
    assert update.field_meta == {
        "tool_name": "extension_delegate",
        "effect_kind": "subagent",
        "agent": "explore",
        "task": "Explore",
        "child_session_id": "child-1",
        "turn_count": 2,
        "response": "Interrupted",
    }


def test_an_agent_change_checkpoint_stays_out_of_the_conversation() -> None:
    checkpoint = PublicCheckpointEntry(
        **_entry_fields("agent-change-1", PublicEntryGenerationStatus.COMPLETED),
        kind="agent_change",
        message="Agent changed to ask",
        details={"agent": "ask"},
    )

    assert replay_history_entry(checkpoint) == []
    assert (
        session_updates_for_event(
            HistoryEntryUpdated(
                previous=checkpoint,
                entry=checkpoint,
                patch=[JsonPatchOperation(op="replace", path="/message", value="x")],
            )
        )
        == []
    )


def test_checkpoints_and_session_titles_use_public_identity_and_metadata() -> None:
    checkpoint = PublicCheckpointEntry(
        **_entry_fields("compact-1", PublicEntryGenerationStatus.IN_PROGRESS),
        kind="compaction",
        message="Compacting context",
        details={"currentContextTokens": 10},
    )
    completed = checkpoint.model_copy(
        update={
            "generation_status": PublicEntryGenerationStatus.COMPLETED,
            "message": "Context compacted",
            "details": {"summaryLength": 100},
        }
    )
    title_notice = PublicNoticeEntry(
        **_entry_fields("notice-1", PublicEntryGenerationStatus.COMPLETED),
        level="info",
        message="Session title updated",
        detail=SessionTitleUpdatedNoticeDetail(title="New title"),
    )

    start = replay_history_entry(checkpoint)[0]
    progress = session_updates_for_event(
        HistoryEntryUpdated(
            previous=checkpoint,
            entry=completed,
            patch=[
                JsonPatchOperation(
                    op="replace", path="/generationStatus", value="completed"
                )
            ],
        )
    )[0]
    replayed_title = replay_history_entry(title_notice)[0]
    live_notice_updates = session_updates_for_event(HistoryEntryAdded(title_notice))
    live_title = session_updates_for_event(
        SessionUpdated(
            previous=_session("Old title", 1_000),
            session=_session("New title", 2_000),
            patch=[JsonPatchOperation(op="replace", path="/title", value="New title")],
        )
    )[0]

    assert isinstance(start, ToolCallStart)
    assert start.tool_call_id == "compact-1"
    assert start.status == "in_progress"
    assert isinstance(progress, ToolCallProgress)
    assert progress.tool_call_id == "compact-1"
    assert progress.status == "completed"
    assert progress.raw_output == {"summaryLength": 100}
    assert isinstance(replayed_title, SessionInfoUpdate)
    assert replayed_title.title == "New title"
    assert live_notice_updates == []
    assert isinstance(live_title, SessionInfoUpdate)
    assert live_title.title == "New title"


def _hook_notice(entry_id: str, detail: HookNoticeDetail) -> PublicNoticeEntry:
    return PublicNoticeEntry(
        **_entry_fields(entry_id, PublicEntryGenerationStatus.COMPLETED),
        level="info",
        message="Hook notice",
        detail=detail,
    )


def test_completed_hook_output_reaches_the_client_live_and_on_replay() -> None:
    notice = _hook_notice(
        "hook-1",
        HookNoticeDetail(
            kind="hook_completed",
            scope=HookScope.POST_TOOL,
            tool_call_id="call-1",
            hook_name="lint",
            status=HookSeverity.WARNING,
            content="2 warnings in main.py",
        ),
    )
    state = PublicSessionState(
        event_id=0, session=_session(None, 2_000), history=[notice]
    )

    live = session_updates_for_event(HistoryEntryAdded(notice))
    replayed = replay_session_updates(state)

    expected = AgentThoughtChunk(
        session_update="agent_thought_chunk",
        content=AcpTextContentBlock(type="text", text="[lint] 2 warnings in main.py"),
        message_id="hook-1",
    )
    assert live == [expected]
    assert replayed == [expected]


def test_hook_lifecycle_notices_without_output_stay_hidden() -> None:
    notices = [
        _hook_notice("run-start", HookNoticeDetail(kind="hook_run_started")),
        _hook_notice("start", HookNoticeDetail(kind="hook_started", hook_name="lint")),
        _hook_notice(
            "silent",
            HookNoticeDetail(
                kind="hook_completed", hook_name="lint", status=HookSeverity.OK
            ),
        ),
        _hook_notice("run-end", HookNoticeDetail(kind="hook_run_completed")),
    ]

    for notice in notices:
        assert session_updates_for_event(HistoryEntryAdded(notice)) == []
        assert replay_history_entry(notice) == []


def test_live_session_update_falls_back_to_preview_when_untitled() -> None:
    # The first user message sets the preview on a still-untitled session; the
    # client renders the title verbatim, so the update must carry the preview.
    updates = session_updates_for_event(
        SessionUpdated(
            previous=_session(None, 1_000, preview=""),
            session=_session(None, 2_000, preview="MARKER-ONE: first turn"),
            patch=[
                JsonPatchOperation(
                    op="replace", path="/preview", value="MARKER-ONE: first turn"
                )
            ],
        )
    )

    assert len(updates) == 1
    assert isinstance(updates[0], SessionInfoUpdate)
    assert updates[0].title == "MARKER-ONE: first turn"


def test_live_session_update_prefers_generated_title_over_preview() -> None:
    updates = session_updates_for_event(
        SessionUpdated(
            previous=_session(None, 1_000, preview="MARKER-ONE"),
            session=_session("Generated title", 2_000, preview="MARKER-ONE"),
            patch=[
                JsonPatchOperation(op="replace", path="/title", value="Generated title")
            ],
        )
    )

    assert len(updates) == 1
    assert isinstance(updates[0], SessionInfoUpdate)
    assert updates[0].title == "Generated title"


def test_replay_falls_back_to_preview_when_untitled() -> None:
    state = PublicSessionState(
        event_id=0, session=_session(None, 2_000, preview="MARKER-PREV"), history=[]
    )

    updates = replay_session_updates(state)

    assert len(updates) == 1
    assert isinstance(updates[0], SessionInfoUpdate)
    assert updates[0].title == "MARKER-PREV"


def test_every_effect_kind_maps_to_an_acp_tool_kind() -> None:
    # _TOOL_KINDS is indexed, not looked up, so a kind added to the enum without
    # a mapping here raises KeyError the first time ACP replays or streams an
    # entry carrying it - on session/load of a session another frontend made.
    assert [kind for kind in ToolEffectKind if kind not in _TOOL_KINDS] == []


def test_in_progress_edit_diff_shows_crlf_edit_strings_with_lf() -> None:
    edit = PublicEffectEntry(
        **_entry_fields("edit-effect", PublicEntryGenerationStatus.IN_PROGRESS),
        title="Edit",
        detail=FileEditEffectDetail(
            tool_name="edit",
            input=FileEditEffectInput(
                file_path="app.py", old_string="a\r\nb\r", new_string="A\r\nB\r"
            ),
            display=_display("Editing app.py"),
        ),
        state=RunningEffectState(output_text=""),
    )

    update = replay_history_entry(edit)[0]

    assert isinstance(update, ToolCallStart)
    assert update.content is not None
    diff = update.content[0]
    assert isinstance(diff, FileEditToolCallContent)
    assert (diff.old_text, diff.new_text) == ("a\nb\n", "A\nB\n")
