from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, assert_never, cast

from acp.schema import (
    AgentMessageChunk,
    AgentPlanContentUpdate,
    AgentPlanRemovedUpdate,
    AgentPlanUpdate,
    AgentThoughtChunk,
    BlobResourceContents as AcpBlobResourceContents,
    ContentToolCallContent,
    EmbeddedResourceContentBlock as AcpEmbeddedResourceContentBlock,
    FileEditToolCallContent,
    ImageContentBlock as AcpImageContentBlock,
    PlanEntry,
    PlanUpdateItems,
    ResourceContentBlock as AcpResourceContentBlock,
    SessionInfoUpdate,
    TextContentBlock as AcpTextContentBlock,
    TextResourceContents as AcpTextResourceContents,
    ToolCallLocation,
    ToolCallProgress,
    ToolCallStart,
    ToolCallStatus,
    ToolCallUpdate,
    ToolKind,
    UserMessageChunk,
)
from pydantic import BaseModel, JsonValue

from vibe.acp._schema import SessionUpdate, ToolCallContentVariant
from vibe.acp.user_display_content import USER_DISPLAY_CONTENT_META_KEY
from vibe.app_server._conversation_summary import summary_details
from vibe.app_server.events import (
    AppServerEvent,
    HistoryEntryAdded,
    HistoryEntryUpdated,
    SessionUpdated,
)
from vibe.app_server.models import (
    BlockedEffectState,
    CancelledEffectState,
    CompletedEffectState,
    EffectDetail,
    FailedEffectState,
    FileEditEffectBatchInput,
    FileEditEffectDetail,
    FileEditEffectOutput,
    FileImageSource,
    FileReadEffectDetail,
    FileReadEffectInput,
    FileReadEffectOutput,
    FileSearchEffectDetail,
    FileSearchEffectInput,
    FileSearchEffectOutput,
    FileWriteEffectDetail,
    FileWriteEffectInput,
    FileWriteEffectOutput,
    HookNoticeDetail,
    ImageContentBlock,
    InlineImageSource,
    PendingEffectState,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicNoticeEntry,
    PublicReasoningEntry,
    PublicSession,
    PublicSessionState,
    ResourceContentBlock,
    RunningEffectState,
    SessionTitleUpdatedNoticeDetail,
    ShellEffectDetail,
    ShellEffectOutput,
    SkillEffectDetail,
    SkillEffectInput,
    SkillEffectOutput,
    SkippedEffectState,
    SubagentEffectDetail,
    SubagentEffectOutput,
    TextContentBlock,
    TodoEffectDetail,
    TodoEffectInput,
    TodoEffectItem,
    TodoEffectOutput,
    WebFetchEffectDetail,
    WebFetchEffectInput,
    WebFetchEffectOutput,
    WebSearchEffectDetail,
    WebSearchEffectInput,
    WebSearchEffectOutput,
    effect_input_json,
)
from vibe.user_content import UserBlobResource, UserResourceLink, UserTextResource
from vibe.utils.io import normalize_edit_strings
from vibe.utils.tool_presentation import ToolEffectKind

type _AcpMessageChunk = UserMessageChunk | AgentMessageChunk


_TOOL_KINDS: dict[ToolEffectKind, ToolKind] = {
    ToolEffectKind.TOOL: "other",
    ToolEffectKind.SHELL: "execute",
    ToolEffectKind.FILE_EDIT: "edit",
    ToolEffectKind.FILE_SEARCH: "search",
    ToolEffectKind.FILE_READ: "read",
    ToolEffectKind.TODO: "other",
    ToolEffectKind.FILE_WRITE: "edit",
    ToolEffectKind.USER_QUESTION: "other",
    ToolEffectKind.WEB_SEARCH: "search",
    ToolEffectKind.WEB_FETCH: "fetch",
    ToolEffectKind.SKILL: "read",
    ToolEffectKind.SUBAGENT: "think",
    ToolEffectKind.WORKTREE: "other",
    ToolEffectKind.PROCESS: "execute",
    # Session-private notes, not project files: an editor should not show them
    # as workspace edits.
    ToolEffectKind.SCRATCHPAD: "other",
}


# Recorded in the session journal but not shown in the conversation.
_JOURNAL_ONLY_CHECKPOINT_KINDS = frozenset({"agent_change"})

# A session holds one todo list, so a client that takes plans by ID gets it as
# this one plan across turns, live and on replay alike.
TODO_PLAN_ID = "todo"

# Checkpoints after which the session's todo list is empty.
_TODO_CLEARING_CHECKPOINT_KINDS = frozenset({"rewind", "rollback", "clear"})


def _clears_todos(entry: PublicCheckpointEntry) -> bool:
    if entry.kind in _TODO_CLEARING_CHECKPOINT_KINDS:
        return True
    # A summary from here cuts the history like a rewind and forgets the list too.
    if entry.kind != "summary":
        return False
    details = summary_details(entry)
    return details is not None and details.scope == "from_here"


type _PlanUpdate = AgentPlanUpdate | AgentPlanContentUpdate | AgentPlanRemovedUpdate


def replay_session_updates(
    state: PublicSessionState,
    *,
    plans_by_id: bool = False,
    base_dir: Path | None = None,
) -> list[SessionUpdate]:
    updates: list[SessionUpdate] = []
    if display_title := _display_title(state.session):
        updates.append(_session_info_update(display_title, state.session.updated_at))
    for entry in state.history or []:
        if isinstance(entry, PublicNoticeEntry) and isinstance(
            entry.detail, SessionTitleUpdatedNoticeDetail
        ):
            continue
        updates.extend(
            replay_history_entry(entry, plans_by_id=plans_by_id, base_dir=base_dir)
        )
    return updates


def replay_history_entry(
    entry: PublicHistoryEntry,
    *,
    plans_by_id: bool = False,
    base_dir: Path | None = None,
) -> list[SessionUpdate]:
    match entry:
        case PublicMessageEntry():
            return _message_updates(entry)
        case PublicReasoningEntry():
            return _reasoning_updates(entry)
        case PublicEffectEntry():
            return _effect_replay_updates(
                entry, plans_by_id=plans_by_id, base_dir=base_dir
            )
        case PublicCheckpointEntry():
            return _checkpoint_updates(entry, plans_by_id=plans_by_id)
        case PublicNoticeEntry():
            return _notice_updates(entry)
        case _:
            return []


def _notice_updates(entry: PublicNoticeEntry) -> list[SessionUpdate]:
    match entry.detail:
        case SessionTitleUpdatedNoticeDetail(title=title):
            return [_session_info_update(title, entry.updated_at)]
        case HookNoticeDetail() as detail:
            return _hook_updates(entry.id, detail)
        case _:
            return []


def _hook_updates(entry_id: str, detail: HookNoticeDetail) -> list[SessionUpdate]:
    # Like the TUI, show only a finished hook's output; lifecycle notices stay hidden.
    if detail.kind != "hook_completed" or not detail.hook_name or not detail.content:
        return []
    return [
        AgentThoughtChunk(
            session_update="agent_thought_chunk",
            content=AcpTextContentBlock(
                type="text", text=f"[{detail.hook_name}] {detail.content}"
            ),
            message_id=entry_id,
        )
    ]


def session_updates_for_event(
    event: AppServerEvent,
    *,
    omit_user_message_id: str | None = None,
    plans_by_id: bool = False,
    base_dir: Path | None = None,
) -> list[SessionUpdate]:
    match event:
        case HistoryEntryAdded(entry=entry) | HistoryEntryUpdated(entry=entry) if (
            _is_user_message(entry, omit_user_message_id)
        ):
            return []
        case HistoryEntryAdded(entry=entry):
            return _added_entry_updates(
                entry, plans_by_id=plans_by_id, base_dir=base_dir
            )
        case HistoryEntryUpdated(previous=previous, entry=entry):
            return _updated_entry_updates(
                previous, entry, plans_by_id=plans_by_id, base_dir=base_dir
            )
        case SessionUpdated(previous=previous, session=session):
            # The client renders the title verbatim, so fold the first-message
            # preview into the effective title: an untitled session still gets a
            # readable label, and the update fires when the preview first lands.
            display_title = _display_title(session)
            if _display_title(previous) == display_title:
                return []
            return [_session_info_update(display_title, session.updated_at)]
        case _:
            return []


def _is_user_message(entry: PublicHistoryEntry, message_id: str | None) -> bool:
    return (
        message_id is not None
        and isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and entry.id == message_id
    )


def _added_entry_updates(
    entry: PublicHistoryEntry, *, plans_by_id: bool, base_dir: Path | None = None
) -> list[SessionUpdate]:
    if isinstance(entry, PublicNoticeEntry) and isinstance(
        entry.detail, SessionTitleUpdatedNoticeDetail
    ):
        return []
    return replay_history_entry(entry, plans_by_id=plans_by_id, base_dir=base_dir)


def _updated_entry_updates(
    previous: PublicHistoryEntry,
    entry: PublicHistoryEntry,
    *,
    plans_by_id: bool,
    base_dir: Path | None = None,
) -> list[SessionUpdate]:
    if isinstance(previous, PublicMessageEntry) and isinstance(
        entry, PublicMessageEntry
    ):
        # Streaming appends every text block to the first one.
        delta = _appended_text(_streamed_text(previous), _streamed_text(entry))
        return _message_updates(entry, text=delta) if delta else []
    if isinstance(previous, PublicReasoningEntry) and isinstance(
        entry, PublicReasoningEntry
    ):
        delta = _appended_text(previous.text, entry.text)
        return _reasoning_updates(entry, text=delta) if delta else []
    if isinstance(previous, PublicEffectEntry) and isinstance(entry, PublicEffectEntry):
        return _effect_progress_updates(
            previous, entry, plans_by_id=plans_by_id, base_dir=base_dir
        )
    if isinstance(previous, PublicCheckpointEntry) and isinstance(
        entry, PublicCheckpointEntry
    ):
        if entry.kind in _JOURNAL_ONLY_CHECKPOINT_KINDS:
            return []
        return [_checkpoint_progress(entry)]
    return []


def _message_updates(
    entry: PublicMessageEntry, *, text: str | None = None
) -> list[SessionUpdate]:
    if text is not None:
        block = AcpTextContentBlock(type="text", text=text)
        return [_message_chunk(entry, block)]

    updates: list[SessionUpdate] = []
    for block in entry.content:
        match block:
            case TextContentBlock(text=block_text) if block_text:
                updates.append(
                    _message_chunk(
                        entry, AcpTextContentBlock(type="text", text=block_text)
                    )
                )
            case ImageContentBlock(attachment=attachment):
                source = attachment.source
                if isinstance(source, InlineImageSource):
                    updates.append(
                        _message_chunk(
                            entry,
                            AcpImageContentBlock(
                                type="image",
                                data=source.data,
                                mime_type=attachment.mime_type,
                            ),
                        )
                    )
                elif isinstance(source, FileImageSource):
                    updates.append(
                        _message_chunk(
                            entry,
                            AcpResourceContentBlock(
                                type="resource_link",
                                name=attachment.alias,
                                uri=source.path,
                                mime_type=attachment.mime_type,
                            ),
                        )
                    )
            case ResourceContentBlock(resource=resource):
                match resource:
                    case UserTextResource():
                        content = AcpEmbeddedResourceContentBlock(
                            type="resource",
                            resource=AcpTextResourceContents(
                                uri=resource.uri,
                                mime_type=resource.media_type,
                                text=resource.text,
                            ),
                        )
                    case UserBlobResource():
                        content = AcpEmbeddedResourceContentBlock(
                            type="resource",
                            resource=AcpBlobResourceContents(
                                uri=resource.uri,
                                mime_type=resource.media_type,
                                blob=resource.blob,
                            ),
                        )
                    case UserResourceLink():
                        content = AcpResourceContentBlock(
                            type="resource_link",
                            name=resource.name or resource.title or resource.uri,
                            uri=resource.uri,
                            title=resource.title,
                            description=resource.description,
                            mime_type=resource.media_type,
                            size=resource.size,
                        )
                    case _:
                        assert_never(resource)
                updates.append(_message_chunk(entry, content))
    return updates


def _message_chunk(
    entry: PublicMessageEntry,
    content: AcpTextContentBlock
    | AcpImageContentBlock
    | AcpResourceContentBlock
    | AcpEmbeddedResourceContentBlock,
) -> _AcpMessageChunk:
    if entry.role == "user":
        field_meta = (
            {
                USER_DISPLAY_CONTENT_META_KEY: entry.user_display_content.model_dump(
                    mode="json", by_alias=True
                )
            }
            if entry.user_display_content is not None
            else None
        )
        return UserMessageChunk(
            session_update="user_message_chunk",
            content=content,
            message_id=entry.id,
            field_meta=field_meta,
        )
    return AgentMessageChunk(
        session_update="agent_message_chunk", content=content, message_id=entry.id
    )


def _reasoning_updates(
    entry: PublicReasoningEntry, *, text: str | None = None
) -> list[SessionUpdate]:
    value = entry.text if text is None else text
    if not value:
        return []
    return [
        AgentThoughtChunk(
            session_update="agent_thought_chunk",
            content=AcpTextContentBlock(type="text", text=value),
            message_id=entry.id,
        )
    ]


def _effect_replay_updates(
    entry: PublicEffectEntry, *, plans_by_id: bool, base_dir: Path | None = None
) -> list[SessionUpdate]:
    updates: list[SessionUpdate] = [_effect_start(entry, base_dir=base_dir)]
    if plan := _plan_update(entry, plans_by_id=plans_by_id):
        updates.append(plan)
    return updates


def _effect_start(
    entry: PublicEffectEntry, *, base_dir: Path | None = None
) -> ToolCallStart:
    return ToolCallStart(
        session_update="tool_call",
        tool_call_id=entry.id,
        title=entry.detail.display.summary or entry.title,
        kind=_TOOL_KINDS[entry.detail.kind],
        status=_effect_status(entry),
        content=_replayed_effect_content(entry),
        locations=_effect_locations(entry, base_dir=base_dir),
        raw_input=effect_input_json(entry.detail),
        raw_output=_raw_output(entry),
        field_meta=_effect_meta(entry, base_dir=base_dir),
    )


def permission_tool_call(
    tool_call_id: str,
    title: str,
    effect: EffectDetail,
    *,
    include_content: bool = True,
    status: ToolCallStatus | None = "pending",
    resolved_path: str | None = None,
    reason: str | None = None,
    base_dir: Path | None = None,
) -> ToolCallUpdate:
    field_meta = _tool_meta(effect)
    if reason:
        field_meta["approval_reason"] = reason
    return ToolCallUpdate(
        tool_call_id=tool_call_id,
        title=effect.display.summary or title,
        kind=_TOOL_KINDS[effect.kind],
        status=status,
        content=_call_effect_content(effect) if include_content else None,
        locations=_call_effect_locations(
            effect, resolved_path=resolved_path, base_dir=base_dir
        ),
        raw_input=effect_input_json(effect),
        field_meta=field_meta,
    )


def _call_effect_locations(
    detail: EffectDetail,
    *,
    resolved_path: str | None = None,
    base_dir: Path | None = None,
) -> list[ToolCallLocation] | None:
    authoritative = (
        _resolved_path(resolved_path, base_dir=base_dir)
        if resolved_path and resolved_path.strip()
        else None
    )
    match detail:
        case FileEditEffectDetail(input=value) | FileWriteEffectDetail(input=value) if (
            value is not None
        ):
            if authoritative is not None:
                return [ToolCallLocation(path=authoritative)]
            return _file_locations(value.file_path, base_dir=base_dir)
        case FileReadEffectDetail(input=FileReadEffectInput() as value):
            location = _read_call_location(
                value, base_dir=base_dir, path_override=authoritative
            )
            return [location] if location is not None else None
        case WebFetchEffectDetail(input=WebFetchEffectInput() as value):
            return [
                ToolCallLocation(
                    path=_normalized_web_url(value.url), field_meta={"type": "url"}
                )
            ]
        case _:
            return (
                [ToolCallLocation(path=authoritative)]
                if authoritative is not None
                else None
            )


def _effect_progress_updates(
    previous: PublicEffectEntry,
    entry: PublicEffectEntry,
    *,
    plans_by_id: bool,
    base_dir: Path | None = None,
) -> list[SessionUpdate]:
    previous_output = _output_text(previous)
    output = _output_text(entry)
    output_delta = _text_delta(previous_output, output)
    became_terminal = (
        previous.generation_status is PublicEntryGenerationStatus.IN_PROGRESS
        and entry.generation_status is PublicEntryGenerationStatus.COMPLETED
    )
    running = entry.generation_status is PublicEntryGenerationStatus.IN_PROGRESS
    if (
        (became_terminal or running)
        and isinstance(entry.detail, ShellEffectDetail)
        and previous_output
        and not output.startswith(previous_output)
    ):
        # The client only appends to what it holds. The result's text joins
        # stdout and stderr captured apart, so it may order them differently
        # from the output streamed as it came, and a running call's output
        # may start over. Sending it whole would show the output twice;
        # ``raw_output`` still carries the result.
        output_delta = ""
    state_changed = previous.state.status != entry.state.status
    detail_changed = previous.detail != entry.detail

    content: list[ToolCallContentVariant] = []
    if output_delta:
        content.append(_text_tool_content(output_delta))
    if became_terminal or state_changed:
        content.extend(_result_effect_content(entry, output_delta))
    if detail_changed:
        content.extend(_call_effect_content(entry.detail) or [])

    progress = ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id=entry.id,
        title=(entry.detail.display.summary or entry.title) if detail_changed else None,
        kind=_TOOL_KINDS[entry.detail.kind],
        status=_effect_status(entry),
        content=content or None,
        locations=(
            _effect_locations(entry, base_dir=base_dir)
            if detail_changed or became_terminal or state_changed
            else None
        ),
        raw_input=effect_input_json(entry.detail) if detail_changed else None,
        raw_output=(_raw_output(entry) if became_terminal or state_changed else None),
        field_meta=_effect_meta(entry, base_dir=base_dir),
    )
    updates: list[SessionUpdate] = [progress]
    if became_terminal or state_changed:
        if plan := _plan_update(entry, plans_by_id=plans_by_id):
            updates.append(plan)
    return updates


def _replayed_effect_content(
    entry: PublicEffectEntry,
) -> list[ToolCallContentVariant] | None:
    if entry.generation_status is PublicEntryGenerationStatus.IN_PROGRESS:
        content = _call_effect_content(entry.detail) or []
        if output := _output_text(entry):
            content.append(_text_tool_content(output))
        return content or None

    output = _output_text(entry)
    content = _result_effect_content(entry, output)
    if output:
        content.insert(0, _text_tool_content(output))
    return content or None


def _result_effect_content(
    entry: PublicEffectEntry, output_delta: str
) -> list[ToolCallContentVariant]:
    content: list[ToolCallContentVariant] = []
    match entry.detail:
        case ShellEffectDetail() if isinstance(entry.state, CompletedEffectState):
            # The transcript arrives as output; a trailer would repeat its tail.
            return []
        case FileEditEffectDetail():
            if value := _effect_output(entry, FileEditEffectOutput):
                if value.occurrences:
                    content.extend(
                        FileEditToolCallContent(
                            type="diff",
                            path=value.file,
                            old_text=occurrence.old_text,
                            new_text=occurrence.new_text,
                        )
                        for occurrence in value.occurrences
                    )
                elif value.old_string is not None and value.new_string is not None:
                    content.append(
                        FileEditToolCallContent(
                            type="diff",
                            path=value.file,
                            old_text=value.old_string,
                            new_text=value.new_string,
                        )
                    )
        case FileWriteEffectDetail():
            if value := _effect_output(entry, FileWriteEffectOutput):
                content.append(
                    FileEditToolCallContent(
                        type="diff",
                        path=value.file_path,
                        old_text=None,
                        new_text=value.content,
                    )
                )
    display = _result_display_text(entry)
    if display and display != output_delta:
        content.append(_text_tool_content(display))
    return content


def _call_effect_content(detail: EffectDetail) -> list[ToolCallContentVariant] | None:
    match detail:
        case FileEditEffectDetail(input=value) if value is not None:
            changes = (
                value.changes
                if isinstance(value, FileEditEffectBatchInput)
                else (value,)
            )
            content: list[ToolCallContentVariant] = []
            for change in changes:
                old_text, new_text = normalize_edit_strings(
                    change.old_string, change.new_string
                )
                content.append(
                    FileEditToolCallContent(
                        type="diff",
                        path=value.file_path,
                        old_text=old_text,
                        new_text=new_text,
                    )
                )
            return content
        case FileWriteEffectDetail(input=FileWriteEffectInput() as value):
            return [
                FileEditToolCallContent(
                    type="diff",
                    path=value.file_path,
                    old_text=None,
                    new_text=value.content,
                )
            ]
    text = detail.display.content
    if text:
        return [_text_tool_content(text)]
    return None


def _effect_locations(
    entry: PublicEffectEntry, *, base_dir: Path | None = None
) -> list[ToolCallLocation] | None:
    match entry.detail:
        case FileEditEffectDetail(input=value) if value is not None:
            output = _effect_output(entry, FileEditEffectOutput)
            path = output.file if output is not None else value.file_path
            locations = _file_locations(path, base_dir=base_dir)
        case FileWriteEffectDetail(input=value) if value is not None:
            output = _effect_output(entry, FileWriteEffectOutput)
            path = output.file_path if output is not None else value.file_path
            locations = _file_locations(path, base_dir=base_dir)
        case FileSearchEffectDetail():
            locations = _file_search_locations(entry, base_dir=base_dir)
        case FileReadEffectDetail(input=FileReadEffectInput() as value):
            output = _effect_output(entry, FileReadEffectOutput)
            if output is not None:
                location = _read_result_location(output, base_dir=base_dir)
            else:
                location = _read_call_location(value, base_dir=base_dir)
            locations = [location] if location is not None else None
        case WebSearchEffectDetail():
            locations = _web_search_locations(entry)
        case WebFetchEffectDetail(input=WebFetchEffectInput() as value):
            locations = _web_fetch_locations(entry, value)
        case SkillEffectDetail():
            locations = _skill_locations(entry, base_dir=base_dir)
        case _:
            locations = None
    return locations


def _file_search_locations(
    entry: PublicEffectEntry, *, base_dir: Path | None = None
) -> list[ToolCallLocation] | None:
    output = _effect_output(entry, FileSearchEffectOutput)
    if output is None:
        return None
    locations = [
        ToolCallLocation(
            path=_resolved_path(match.path, base_dir=base_dir) or match.path,
            line=match.line,
        )
        for match in output.parsed_matches
    ]
    return locations or None


def _web_search_locations(entry: PublicEffectEntry) -> list[ToolCallLocation] | None:
    output = _effect_output(entry, WebSearchEffectOutput)
    if output is None:
        return None
    locations = [
        ToolCallLocation(
            path=source.url, field_meta={"type": "url", "title": source.title}
        )
        for source in output.sources
    ]
    return locations or None


def _web_fetch_locations(
    entry: PublicEffectEntry, value: WebFetchEffectInput
) -> list[ToolCallLocation]:
    output = _effect_output(entry, WebFetchEffectOutput)
    if output is None:
        return [
            ToolCallLocation(
                path=_normalized_web_url(value.url), field_meta={"type": "url"}
            )
        ]
    return [
        ToolCallLocation(
            path=output.url,
            field_meta={
                "type": "url",
                "char_count": len(output.content),
                "truncated": output.was_truncated,
            },
        )
    ]


def _skill_locations(
    entry: PublicEffectEntry, *, base_dir: Path | None = None
) -> list[ToolCallLocation] | None:
    output = _effect_output(entry, SkillEffectOutput)
    if output is None or output.skill_dir is None:
        return None
    return _file_locations(output.skill_dir, base_dir=base_dir)


def _file_locations(
    value: str, *, base_dir: Path | None = None
) -> list[ToolCallLocation] | None:
    path = _resolved_path(value, base_dir=base_dir)
    return [ToolCallLocation(path=path)] if path is not None else None


def _read_call_location(
    value: FileReadEffectInput,
    *,
    base_dir: Path | None = None,
    path_override: str | None = None,
) -> ToolCallLocation | None:
    path = path_override or _resolved_path(value.file_path, base_dir=base_dir)
    if path is None:
        return None
    if value.limit != FileReadEffectInput.DEFAULT_LIMIT:
        return ToolCallLocation(
            path=path,
            field_meta={
                "type": "file_range",
                "offset": value.offset,
                "limit": value.limit,
            },
        )
    return ToolCallLocation(path=path, line=value.offset, field_meta={"type": "file"})


def _read_result_location(
    value: FileReadEffectOutput, *, base_dir: Path | None = None
) -> ToolCallLocation | None:
    path = _resolved_path(value.file_path, base_dir=base_dir)
    if path is None:
        return None
    if (
        value.requested_limit != FileReadEffectInput.DEFAULT_LIMIT
        or value.was_truncated
    ):
        return ToolCallLocation(
            path=path,
            field_meta={
                "type": "file_range",
                "offset": value.start_line,
                "limit": value.num_lines,
            },
        )
    return ToolCallLocation(
        path=path, line=value.requested_offset, field_meta={"type": "file"}
    )


def _resolved_path(value: str, *, base_dir: Path | None = None) -> str | None:
    # Tool-call paths come from model output and may be invalid for the OS.
    try:
        candidate = Path(value)
        if not candidate.is_absolute() and base_dir is not None:
            candidate = base_dir / candidate
        return str(candidate.resolve())
    except (OSError, ValueError, RuntimeError):
        return None


def _normalized_web_url(value: str) -> str:
    raw = value.lstrip("/") if value.startswith("//") else value
    if raw.startswith(("http://", "https://")):
        return raw
    return f"https://{raw}"


def _effect_output[ModelT: BaseModel](
    entry: PublicEffectEntry, model_type: type[ModelT]
) -> ModelT | None:
    if not isinstance(entry.state, CompletedEffectState):
        return None
    if entry.state.output is None:
        return None
    return model_type.model_validate(entry.state.output)


def _todo_items(entry: PublicEffectEntry) -> list[TodoEffectItem] | None:
    """The session's todo list after ``entry``, or None when it does not say.

    Only a todo call that ran reads or sets the list: one still running, failed
    or skipped left it as it was.
    """
    if not isinstance(entry.detail, TodoEffectDetail):
        return None
    if not isinstance(entry.state, CompletedEffectState) or (
        entry.state.decision == "skip"
    ):
        return None
    if output := _effect_output(entry, TodoEffectOutput):
        return output.todos
    # A result too large to keep comes without output; a write still stored
    # the list it sent, a read gives nothing to show.
    value = entry.detail.input
    if isinstance(value, TodoEffectInput) and value.action == "write":
        return value.todos or []
    return None


def _effect_status(entry: PublicEffectEntry) -> ToolCallStatus:
    state = entry.state
    if isinstance(state, PendingEffectState):
        return "pending"
    if isinstance(state, RunningEffectState | BlockedEffectState):
        return "in_progress"
    if isinstance(state, CompletedEffectState):
        if isinstance(entry.detail, SubagentEffectDetail):
            output = _effect_output(entry, SubagentEffectOutput)
            if output is not None and not output.completed:
                return "failed"
        return "completed"
    return "failed"


def _raw_output(entry: PublicEffectEntry) -> JsonValue:
    state = entry.state
    if isinstance(state, CompletedEffectState):
        return state.output
    if isinstance(state, FailedEffectState):
        if state.output is not None:
            return state.output
        return state.error.model_dump(mode="json", by_alias=True)
    if isinstance(state, CancelledEffectState | SkippedEffectState):
        return state.reason
    return None


def _output_text(entry: PublicEffectEntry) -> str:
    state = entry.state
    if isinstance(
        state,
        RunningEffectState
        | BlockedEffectState
        | CompletedEffectState
        | FailedEffectState
        | CancelledEffectState,
    ):
        return state.output_text
    return ""


def _result_display_text(entry: PublicEffectEntry) -> str:
    state = entry.state
    if isinstance(state, CompletedEffectState | FailedEffectState):
        return state.display.text
    if isinstance(state, CancelledEffectState) and state.display is not None:
        return state.display.text
    if isinstance(state, SkippedEffectState):
        return state.display.text
    return ""


def _tool_meta(detail: EffectDetail) -> dict[str, JsonValue]:
    return {
        "tool_name": {
            "file_system.read_file": "read_file",
            "file_system.write_file": "write_file",
            "file_system.edit": "edit",
            "file_system.bash": "bash",
            "skill.read": "skill",
        }.get(detail.tool_name, detail.tool_name),
        "effect_kind": detail.kind.value,
    }


def _effect_meta(
    entry: PublicEffectEntry, *, base_dir: Path | None = None
) -> dict[str, JsonValue]:
    meta = _tool_meta(entry.detail)
    match entry.detail:
        case ShellEffectDetail():
            output = _effect_output(entry, ShellEffectOutput)
            if output is not None and output.truncated:
                meta["output_truncated"] = True
        case FileSearchEffectDetail(input=FileSearchEffectInput() as value):
            meta.update(
                query=value.pattern,
                search_path=_resolved_path(value.path, base_dir=base_dir) or value.path,
            )
        case WebSearchEffectDetail(input=WebSearchEffectInput() as value):
            meta["query"] = value.query
        case SkillEffectDetail(input=SkillEffectInput() as value):
            output = _effect_output(entry, SkillEffectOutput)
            meta["skill_name"] = output.name if output is not None else value.name
        case SubagentEffectDetail(input=value):
            if value is not None:
                meta.update(agent=value.agent, task=value.task)
            if entry.detail.child_session_id is not None:
                meta["child_session_id"] = entry.detail.child_session_id
            if output := _effect_output(entry, SubagentEffectOutput):
                meta.update(turn_count=output.turns_used, response=output.response)
    return meta


def _plan_update(entry: PublicEffectEntry, *, plans_by_id: bool) -> _PlanUpdate | None:
    items = _todo_items(entry)
    if items is None:
        return None

    plan_entries: list[PlanEntry] = []
    for item in items:
        status = item.status.value
        if status == "cancelled":
            continue
        if status not in {"pending", "in_progress", "completed"}:
            status = "pending"
        plan_entries.append(
            PlanEntry(
                content=item.content,
                status=cast(Literal["pending", "in_progress", "completed"], status),
                priority=cast(Literal["low", "medium", "high"], item.priority.value),
            )
        )
    meta: dict[str, JsonValue] = {"effect_entry_id": entry.id}
    if not plans_by_id:
        return AgentPlanUpdate(
            session_update="plan", entries=plan_entries, field_meta=meta
        )
    # An emptied list is an abandoned plan: removing it closes it in the client,
    # where an empty plan would stay open. A later write reopens the same ID.
    if not plan_entries:
        return todo_plan_removed()
    return AgentPlanContentUpdate(
        session_update="plan_update",
        plan=PlanUpdateItems(type="items", plan_id=TODO_PLAN_ID, entries=plan_entries),
        field_meta=meta,
    )


def todo_plan_removed() -> AgentPlanRemovedUpdate:
    return AgentPlanRemovedUpdate(session_update="plan_removed", plan_id=TODO_PLAN_ID)


def _checkpoint_updates(
    entry: PublicCheckpointEntry, *, plans_by_id: bool
) -> list[SessionUpdate]:
    if entry.kind in _JOURNAL_ONLY_CHECKPOINT_KINDS:
        return []
    updates: list[SessionUpdate] = [_checkpoint_start(entry)]
    if plans_by_id and _clears_todos(entry):
        updates.append(todo_plan_removed())
    return updates


def _checkpoint_start(entry: PublicCheckpointEntry) -> ToolCallStart:
    return ToolCallStart(
        session_update="tool_call",
        tool_call_id=entry.id,
        title=entry.message or _checkpoint_title(entry.kind),
        kind="think",
        status=(
            "completed"
            if entry.generation_status is PublicEntryGenerationStatus.COMPLETED
            else "in_progress"
        ),
        content=(
            [_text_tool_content(entry.message)] if entry.message is not None else None
        ),
        raw_input=entry.details,
        field_meta={"checkpoint_kind": entry.kind},
    )


def _checkpoint_progress(entry: PublicCheckpointEntry) -> ToolCallProgress:
    return ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id=entry.id,
        title=entry.message or _checkpoint_title(entry.kind),
        kind="think",
        status=(
            "completed"
            if entry.generation_status is PublicEntryGenerationStatus.COMPLETED
            else "in_progress"
        ),
        content=(
            [_text_tool_content(entry.message)] if entry.message is not None else None
        ),
        raw_output=entry.details,
        field_meta={"checkpoint_kind": entry.kind},
    )


def _checkpoint_title(kind: str) -> str:
    return kind.replace("_", " ").capitalize()


def _text_tool_content(text: str) -> ContentToolCallContent:
    return ContentToolCallContent(
        type="content", content=AcpTextContentBlock(type="text", text=text)
    )


def _text_delta(previous: str, current: str) -> str:
    if current.startswith(previous):
        return current[len(previous) :]
    return current


def _streamed_text(entry: PublicMessageEntry) -> str:
    return "".join(
        block.text for block in entry.content if isinstance(block, TextContentBlock)
    )


def _appended_text(previous: str, current: str) -> str:
    # The client only appends to the text it holds. A committed entry can split
    # or join the streamed text differently, and the client already shows it.
    return current[len(previous) :] if current.startswith(previous) else ""


def _display_title(session: PublicSession) -> str | None:
    # The client renders the title verbatim with no preview fallback, so an
    # untitled session should still show its first-message preview.
    return session.title or session.preview or None


def _session_info_update(title: str | None, updated_at: int) -> SessionInfoUpdate:
    return SessionInfoUpdate(
        session_update="session_info_update",
        title=title,
        updated_at=datetime.fromtimestamp(updated_at / 1000, tz=UTC).isoformat(),
    )
