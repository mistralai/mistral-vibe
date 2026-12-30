"""Project source-neutral Unified tool history into Vibe public effects."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache, partial
import os
from pathlib import Path
import re
import shlex
from typing import Annotated, Literal, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

from vibe.app_server._cron import CronArgs
from vibe.app_server._pr_auto_fix import (
    PullRequestToolError,
    parse_pull_request_reference,
)
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    CompletedEffectState,
    EffectCallDisplay,
    EffectDetail,
    EffectResultDisplay,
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
    FileWriteEffectOutput,
    GenericEffectDetail,
    ProcessEffectDetail,
    PublicCallbackEntry,
    PublicEffectEntry,
    PublicHistoryEntry,
    ScratchpadEffectDetail,
    ScratchpadEffectInput,
    ScratchpadEffectOutput,
    ScratchpadListInput,
    ScratchpadReadInput,
    ScratchpadWriteInput,
    ShellEffectDetail,
    ShellEffectInput,
    ShellEffectOutput,
    SkillEffectDetail,
    SkillEffectInput,
    TodoEffectDetail,
    TodoEffectInput,
    TodoEffectItem,
    TodoEffectOutput,
    UserQuestionEffectDetail,
    UserQuestionRequest,
    UserQuestionResult,
    WebFetchEffectDetail,
    WebFetchEffectInput,
    WebFetchEffectOutput,
    WebSearchEffectDetail,
    WebSearchEffectInput,
    WebSearchEffectOutput,
    WebSearchEffectSource,
)

# The local runtime's file tool annotations.
_SEARCH_REPLACE_ANNOTATION_KEY = "mistralai.vibe.sdk.search_replace"
_WRITE_FILE_ANNOTATION_KEY = "mistralai.vibe.sdk.write_file"
# The target runtime's, shared by write_file and edit. They mirror
# `mistralai.vibe.harness.sandbox_helpers`, which the app server does not
# depend on; tests pin the names.
_FILE_DIFF_PREVIEW_BLOCKS_ANNOTATION_KEY = (
    "mistralai.vibe.harness.file_diff_preview_blocks"
)
_FILE_PREVIOUS_CONTENT_ANNOTATION_KEY = "mistralai.vibe.harness.file_previous_content"
# Where the target runtime puts them: on the result history entry, beside its
# result, which the Session API projection copies into the result's `_meta`.
TARGET_FILE_CHANGE_ANNOTATION_KEYS = (
    _FILE_DIFF_PREVIEW_BLOCKS_ANNOTATION_KEY,
    _FILE_PREVIOUS_CONTENT_ANNOTATION_KEY,
)
# The target runtime's edit warning when it dropped diff blocks past its preview
# limits: the blocks it kept cover only part of the change.
_TARGET_PREVIEW_TRUNCATED_WARNING = (
    "edit preview truncated because the diff exceeds preview limits"
)
type UnifiedToolCategory = Literal[
    "cron",
    "file_edit",
    "file_read",
    "file_search",
    "file_write",
    "scratchpad",
    "shell",
    "skill",
    "todo",
    "web_fetch",
    "web_search",
]


class _SourceModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _ReadArguments(_SourceModel):
    path: str = Field(min_length=1)
    offset: int = Field(default=0, ge=-1)
    limit: int | None = Field(default=FileReadEffectInput.DEFAULT_LIMIT, ge=1)


class _ReadResult(_SourceModel):
    path: str = Field(min_length=1)
    content: str
    offset: int = Field(ge=0)
    lines_read: int = Field(ge=0)
    was_truncated: bool = False


class _WriteArguments(_SourceModel):
    path: str = Field(min_length=1)
    content: str


class _WriteResult(_SourceModel):
    path: str = Field(min_length=1)
    # Required: a Runtime that does not report this leaves the call generic
    # rather than having it read as a creation.
    file_existed: bool


class _EditArguments(_SourceModel):
    file_path: str = Field(min_length=1)
    old_string: str = Field(min_length=1)
    new_string: str
    replace_all: bool = False

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if self.old_string == self.new_string:
            raise ValueError("old_string and new_string must differ")
        return self


class _EditResult(_SourceModel):
    file: str = Field(min_length=1)
    warnings: list[str] = Field(default_factory=list)


class _EditPreview(_SourceModel):
    old_start_line: int = Field(ge=1)
    new_start_line: int | None = None
    old_lines: list[str]
    new_lines: list[str]


class _EditAnnotations(_SourceModel):
    blocks: list[_EditPreview] = Field(min_length=1)
    previous_content: str | None = None


class _WriteFileAnnotations(_SourceModel):
    previous_content: str


class _TargetPreviousContent(_SourceModel):
    """The target runtime's replaced text, flat in ``_meta``.

    Absent for a new, binary, non-UTF-8 or oversized file.
    """

    previous_content: str | None = Field(
        default=None, alias=_FILE_PREVIOUS_CONTENT_ANNOTATION_KEY
    )


class _TargetEditAnnotations(_TargetPreviousContent):
    """The target runtime's edit annotations: its diff blocks are absent for an
    unchanged file, and partial or absent past its preview limits.
    """

    blocks: list[_EditPreview] = Field(
        default_factory=list, alias=_FILE_DIFF_PREVIEW_BLOCKS_ANNOTATION_KEY
    )


class _ShellArguments(_SourceModel):
    command: str = Field(min_length=1)
    description: str | None = None


class _SkillArguments(_SourceModel):
    name: str = Field(min_length=1)


class _SleepArguments(_SourceModel):
    seconds: float = Field(gt=0, allow_inf_nan=False)


class _ShellResult(_SourceModel):
    stdout: str = ""
    stderr: str = ""
    output: str = ""
    returncode: int = 0
    was_truncated: bool = False


class _WebSearchArguments(_SourceModel):
    query: str = Field(min_length=1)


class _WebSearchSource(_SourceModel):
    title: str
    url: str


class _WebSearchResult(_SourceModel):
    query: str
    answer: str = ""
    sources: list[_WebSearchSource] = Field(default_factory=list)


class _WebFetchArguments(_SourceModel):
    url: str = Field(min_length=1)
    timeout: int | None = None


class _WebFetchResult(_SourceModel):
    url: str
    content: str = ""
    content_type: str = ""
    was_truncated: bool = False


class _ConnectorWebSearchCard(_SourceModel):
    # The web search connector answers with result cards keyed by the opaque
    # reference id the model cites them under; display rows follow `rank`.
    url: str
    title: str
    rank: int = 0


class _ConnectorOpenUrlPage(_SourceModel):
    url: str
    content: str = ""
    can_open: bool = True


class _GrepArguments(_SourceModel):
    pattern: str = Field(min_length=1)
    path: str = "."
    max_matches: int | None = None
    use_default_ignore: bool = True


class _GrepResult(_SourceModel):
    matches: str = ""
    match_count: int = Field(ge=0)
    was_truncated: bool = False
    parsed_matches: list[FileSearchEffectMatch] = Field(default_factory=list)


class _TodoArguments(_SourceModel):
    action: str = Field(min_length=1)
    todos: list[TodoEffectItem] | None = None


class _TodoResult(_SourceModel):
    verb: str = ""
    todos: list[TodoEffectItem] = Field(default_factory=list)
    total_count: int = Field(ge=0)


class _ScratchpadArguments(_SourceModel):
    action: str = Field(min_length=1)
    path: str | None = None
    content: str | None = None


class _ScratchpadResult(_SourceModel):
    verb: str = Field(min_length=1)
    path: str | None = None
    content: str | None = None
    files: list[str] = Field(default_factory=list)


class _CronLoop(_SourceModel):
    id: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    interval_seconds: int | None = Field(default=None, ge=30)
    cron: str | None = None
    next_fire_at: float = Field(allow_inf_nan=False)
    paused: bool = False


class _CronResult(_SourceModel):
    message: str
    loops: list[_CronLoop]
    cleared_count: int | None = Field(default=None, ge=0)


class _ToolResultEnvelope(_SourceModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    content: list[dict[str, JsonValue]] = Field(default_factory=list)
    structured_content: dict[str, JsonValue]
    meta: dict[str, JsonValue] | None = Field(default=None, alias="_meta")

    @model_validator(mode="before")
    @classmethod
    def _wrap_unwrapped_result(cls, data: object) -> object:
        # Target runtime returns the structured result dict directly without an envelope.
        if (
            isinstance(data, dict)
            and "structured_content" not in data
            and not isinstance(data.get("content"), list)
        ):
            wrapped: dict[str, object] = {"structured_content": data}
            if "_meta" in data:
                wrapped["_meta"] = data["_meta"]
            return wrapped
        return data


# Mirrors the tag the Harness stamps into large-output receipts
# (format_truncated_output in harness-core/src/core/features/large_output/mod.rs).
# If the Harness renames it, receipt detection silently breaks.
_TRUNCATED_OUTPUT_TAG = "<truncated-output>"


class _ReceiptBlock(_SourceModel):
    text: str


class _LargeOutputReceipt(_SourceModel):
    content: list[_ReceiptBlock]
    # Only its absence matters, so a normal result is not validated in depth.
    structured_content: object = None


class _ProcessStartArguments(_SourceModel):
    command: str = Field(min_length=1)
    cwd: str = ""
    env: dict[str, str] = Field(default_factory=dict)


class _ProcessStopArguments(_SourceModel):
    process_id: Annotated[str, Field(min_length=1, alias="processId")]


class _ProcessOutputArguments(_SourceModel):
    process_id: Annotated[str, Field(min_length=1, alias="processId")]
    from_: Literal["start", "end"] = Field(default="start", alias="from")
    cursor: int = Field(default=0, ge=0)
    wait_ms: Annotated[int, Field(default=0, ge=0, alias="waitMs")]
    max_bytes: Annotated[int, Field(default=65536, ge=1, alias="maxBytes")]


class _ProcessWriteArguments(_SourceModel):
    process_id: Annotated[str, Field(min_length=1, alias="processId")]
    text: str | None = None
    control: list[str] | None = None
    bytes_base64: Annotated[str | None, Field(default=None, alias="bytesBase64")]


class _ProcessStartResult(_SourceModel):
    process_id: Annotated[str, Field(min_length=1, alias="processId")]
    status: str


class _ProcessStopResult(_SourceModel):
    process_id: Annotated[str, Field(min_length=1, alias="processId")]
    status: str
    exit_code: Annotated[int | None, Field(default=None, alias="exitCode")]


class _ProcessOutputResult(_SourceModel):
    process_id: Annotated[str, Field(min_length=1, alias="processId")]
    status: str
    exit_code: Annotated[int | None, Field(default=None, alias="exitCode")]
    output: str = ""
    output_start_cursor: Annotated[
        int | None, Field(default=None, ge=0, alias="outputStartCursor")
    ]
    next_cursor: Annotated[int, Field(default=0, ge=0, alias="nextCursor")]
    bytes_available: Annotated[int, Field(default=0, ge=0, alias="bytesAvailable")]
    has_more: Annotated[bool, Field(default=False, alias="hasMore")]
    truncated_before: Annotated[bool, Field(default=False, alias="truncatedBefore")]


class _ProcessListResultItem(_SourceModel):
    process_id: Annotated[str, Field(min_length=1, alias="processId")]
    command: str
    status: str
    exit_code: Annotated[int | None, Field(default=None, alias="exitCode")]
    output_path: Annotated[str | None, Field(default=None, alias="outputPath")]


class _ProcessListResult(_SourceModel):
    processes: list[_ProcessListResultItem] = Field(default_factory=list)


class _ProcessWriteResult(_SourceModel):
    process_id: Annotated[str, Field(min_length=1, alias="processId")]
    status: str
    bytes_written: Annotated[int, Field(ge=0, alias="bytesWritten")]


class _ProcessOutputEnvelope(_SourceModel):
    """Wraps a process result with the tool name so ProcessResultWidget can branch."""

    # The projectors build it by field name; without this, aliased fields such
    # as `processId` are dropped as extras and serialized as null.
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    tool_name: str
    process_id: Annotated[str | None, Field(default=None, alias="processId")] = None
    status: str | None = None
    exit_code: Annotated[int | None, Field(default=None, alias="exitCode")] = None
    output: str | None = None
    bytes_available: Annotated[
        int | None, Field(default=None, alias="bytesAvailable")
    ] = None
    has_more: Annotated[bool, Field(default=False, alias="hasMore")] = False
    truncated_before: Annotated[bool, Field(default=False, alias="truncatedBefore")] = (
        False
    )
    processes: list[dict[str, JsonValue]] | None = None
    bytes_written: Annotated[int | None, Field(default=None, alias="bytesWritten")] = (
        None
    )


@dataclass(frozen=True, slots=True)
class _ProjectedCall:
    detail: EffectDetail
    project_result: Callable[[CompletedEffectState], CompletedEffectState]


def project_unified_history_entry(
    entry: PublicHistoryEntry, display_roots: Sequence[Path] = ()
) -> PublicHistoryEntry:
    """Project one migration history entry without mutating source history.

    Displayed file paths under one of ``display_roots`` (first match wins) are
    shown relative to it.
    """
    if isinstance(entry, PublicEffectEntry):
        return _project_effect(entry, display_roots)
    if not isinstance(entry, PublicCallbackEntry):
        return entry
    detail = entry.detail
    if not isinstance(detail, ApprovalCallbackDetail):
        return entry
    projected = _project_call(detail.effect, display_roots)
    if projected is None:
        return entry
    effect_detail = projected.detail
    shell_display = shell_approval_display(detail.effect)
    if shell_display is not None:
        # The prompt shows the command as it will run, not a search summary
        # that drops its flags and extra paths. The projected tool and input
        # stay: the offered answers and grant scopes are derived from them.
        effect_detail = effect_detail.model_copy(update={"display": shell_display})
    if (
        isinstance(effect_detail, WebFetchEffectDetail)
        and effect_detail.input is not None
    ):
        # Approval prompts must always show the full URL including query string,
        # never truncated to the domain alone.
        full_url = effect_detail.input.url
        effect_detail = effect_detail.model_copy(
            update={
                "display": effect_detail.display.model_copy(
                    update={
                        "summary": f"Fetching: {full_url}",
                        "message": full_url,
                        "settled_message": full_url,
                    }
                )
            }
        )
    return entry.model_copy(
        update={"detail": detail.model_copy(update={"effect": effect_detail})}
    )


def unified_tool_category(entry: PublicHistoryEntry) -> UnifiedToolCategory | None:
    """Return a bounded category only for recognized generic source calls."""
    detail: EffectDetail
    if isinstance(entry, PublicEffectEntry):
        detail = entry.detail
    elif isinstance(entry, PublicCallbackEntry) and isinstance(
        entry.detail, ApprovalCallbackDetail
    ):
        detail = entry.detail.effect
    else:
        return None
    if not isinstance(detail, GenericEffectDetail):
        return None
    return _TOOL_CATEGORIES.get(detail.tool_name)


def _project_effect(
    entry: PublicEffectEntry, display_roots: Sequence[Path]
) -> PublicEffectEntry:
    projected = _project_call(entry.detail, display_roots)
    if projected is None:
        return entry
    state = entry.state
    semantic = not isinstance(projected.detail, GenericEffectDetail)
    receipt = (
        _receipt_text(state)
        if semantic and isinstance(state, CompletedEffectState)
        else None
    )
    if isinstance(state, CompletedEffectState) and receipt is not None:
        state = _receipt_state(state, projected.detail, receipt)
    elif isinstance(state, CompletedEffectState):
        try:
            state = projected.project_result(state)
        except (TypeError, ValueError, ValidationError):
            return entry
    return entry.model_copy(update={"detail": projected.detail, "state": state})


def is_large_output_receipt(entry: PublicHistoryEntry) -> bool:
    """Whether the Harness swapped this call's oversized result for a text receipt."""
    return (
        isinstance(entry, PublicEffectEntry)
        and isinstance(entry.state, CompletedEffectState)
        and _receipt_text(entry.state) is not None
    )


def _receipt_text(state: CompletedEffectState) -> str | None:
    try:
        receipt = _LargeOutputReceipt.model_validate(state.output)
    except ValidationError:
        return None
    text = "\n".join(block.text for block in receipt.content)
    if receipt.structured_content is not None or _TRUNCATED_OUTPUT_TAG not in text:
        return None
    return text


def _receipt_state(
    state: CompletedEffectState, detail: EffectDetail, receipt: str
) -> CompletedEffectState:
    # The structured result is gone, so keep the semantic call and settle its
    # header. The receipt does not fit the kind's output, so clients show it
    # from output_text, unless the call already streamed its own output there.
    call = detail.display
    display = EffectResultDisplay(
        success=state.display.success,
        verb=call.settled_verb,
        message=call.settled_message or call.message or call.summary,
        suffix="(truncated)",
    )
    return _completed_state(
        state, None, display, output_text=state.output_text or receipt
    )


def _project_call(
    detail: EffectDetail, display_roots: Sequence[Path]
) -> _ProjectedCall | None:
    if not isinstance(detail, GenericEffectDetail):
        return None
    path_projector = _PATH_PROJECTORS.get(detail.tool_name)
    projector = _CALL_PROJECTORS.get(detail.tool_name)
    try:
        if path_projector is not None:
            return path_projector(detail, display_roots)
        if projector is not None:
            return projector(detail)
    except (TypeError, ValueError, ValidationError):
        return None
    label = _TOOL_LABELS.get(detail.tool_name)
    if label is not None:
        return _project_labeled(detail, label)
    return None


def _display_path(path: str, display_roots: Sequence[Path]) -> str:
    """The path relative to the first display root holding it, else unchanged."""
    target = Path(path)
    if not target.is_absolute():
        return path
    target = Path(os.path.normpath(target))
    for root in display_roots:
        if target.is_relative_to(root):
            relative = target.relative_to(root)
            return target.name if relative == Path() else str(relative)
    return path


def _project_read(
    detail: GenericEffectDetail, display_roots: Sequence[Path]
) -> _ProjectedCall:
    arguments = _ReadArguments.model_validate(detail.input)
    requested_offset = _display_offset(arguments.offset)
    semantic = FileReadEffectDetail(
        tool_name=detail.tool_name,
        input=FileReadEffectInput(
            file_path=arguments.path, offset=requested_offset, limit=arguments.limit
        ),
        display=_file_display(
            "Reading", "Read", _display_path(arguments.path, display_roots)
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _ReadResult.model_validate(envelope.structured_content)
        output = FileReadEffectOutput(
            file_path=result.path,
            content=result.content,
            num_lines=result.lines_read,
            start_line=result.offset + 1,
            requested_offset=requested_offset,
            requested_limit=arguments.limit,
            was_truncated=result.was_truncated,
        )
        path = _display_path(result.path, display_roots)
        if any(block.get("type") == "image" for block in envelope.content):
            message = f"the image {path}"
        else:
            word = "line" if result.lines_read == 1 else "lines"
            message = f"{result.lines_read} {word} from {path}"
        display = EffectResultDisplay(
            success=True,
            verb="Read",
            message=message,
            suffix="(truncated)" if result.was_truncated else "",
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_write(
    detail: GenericEffectDetail, display_roots: Sequence[Path]
) -> _ProjectedCall:
    arguments = _WriteArguments.model_validate(detail.input)
    semantic = FileWriteEffectDetail(
        tool_name=detail.tool_name,
        input=FileWriteEffectInput(file_path=arguments.path, content=arguments.content),
        display=_file_display(
            "Writing",
            "Created",
            _display_path(arguments.path, display_roots),
            content=arguments.content,
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _WriteResult.model_validate(envelope.structured_content)
        previous_content = _replaced_content(envelope)
        output = FileWriteEffectOutput(
            file_path=result.path,
            content=_written_content(arguments.content, previous_content),
            file_existed=result.file_existed,
            previous_content=previous_content,
        )
        display = EffectResultDisplay(
            success=True,
            verb="Updated" if result.file_existed else "Created",
            message=_display_path(result.path, display_roots),
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _written_content(content: str, previous_content: str | None) -> str:
    """The text a write put on disk, so a diff against the replaced text is exact.

    A write reads ``\\n``, ``\\r\\n`` and ``\\r`` as line breaks and keeps the
    dominant line ending of the file it replaces. A new file's line ending
    depends on where the Runtime runs, so its content stands as given.
    """
    if not previous_content:
        return content
    crlf = previous_content.count("\r\n")
    counts = {
        "\r\n": crlf,
        "\n": previous_content.count("\n") - crlf,
        "\r": previous_content.count("\r") - crlf,
    }
    newline = max(counts, key=counts.__getitem__)
    if counts[newline] == 0:
        return content
    lf_content = content.replace("\r\n", "\n").replace("\r", "\n")
    return lf_content if newline == "\n" else lf_content.replace("\n", newline)


def _project_edit(
    detail: GenericEffectDetail, display_roots: Sequence[Path]
) -> _ProjectedCall:
    arguments = _EditArguments.model_validate(detail.input)
    semantic = FileEditEffectDetail(
        tool_name=detail.tool_name,
        input=FileEditEffectInput(
            file_path=arguments.file_path,
            old_string=arguments.old_string,
            new_string=arguments.new_string,
            replace_all=arguments.replace_all,
        ),
        display=_file_display(
            "Editing", "Edited", _display_path(arguments.file_path, display_roots)
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _EditResult.model_validate(envelope.structured_content)
        blocks, previous_content = _edit_annotations(
            envelope, result.warnings, arguments
        )
        output = FileEditEffectOutput(
            file=result.file,
            # Without blocks, the call's own strings stand for the change.
            old_string=None if blocks else arguments.old_string,
            new_string=None if blocks else arguments.new_string,
            occurrences=[
                FileEditEffectOccurrence(
                    start_line=block.old_start_line,
                    new_start_line=block.new_start_line,
                    old_text="".join(block.old_lines),
                    new_text="".join(block.new_lines),
                )
                for block in blocks
            ],
            previous_content=previous_content,
        )
        display = EffectResultDisplay(
            success=True,
            verb="Edited",
            message=_display_path(result.file, display_roots),
            warnings=result.warnings,
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


@dataclass(frozen=True)
class _ShellGrep:
    """A bash command that is a plain grep/rg invocation worth rendering as a search."""

    pattern: str
    path: str


# The harness dropped the grep tool on purpose: the agent greps through bash,
# but a plain `grep`/`rg` call is still worth the search UI. The shell projector
# recognizes unambiguous invocations and renders them as a file search;
# anything ambiguous (pipes, redirects, compound commands, unknown flags, output
# without line numbers or path prefixes) keeps the plain shell display.
_SHELL_OPERATOR_CHARS = frozenset("&|;<>")
# Flags that are safe in both grep and rg and keep the `path:line:content`
# output shape. `-s` means --no-messages in grep and --case-sensitive in rg;
# `-I` means ignore-binary in grep and --no-messages in rg; both are safe.
# Context flags (-A/-B/-C and --context/--after-context/--before-context) and
# invert-match (-v/--invert-match) are rejected on purpose: they print
# non-matching lines, which would parse as matches and inflate the count.
_GREP_SHORT_FLAGS = frozenset("niwEFPI")
_GREP_GREP_ONLY_SHORT_FLAGS = frozenset("asG")
_GREP_SHORT_VALUE_FLAGS = frozenset("me")
_GREP_LONG_FLAGS = frozenset({
    "recursive",
    "line-number",
    "ignore-case",
    "word-regexp",
    "extended-regexp",
    "fixed-strings",
    "text",
    "no-messages",
    "basic-regexp",
    "perl-regexp",
    "pcre2",
})
_GREP_RG_ONLY_LONG_FLAGS = frozenset({
    "no-ignore",
    "hidden",
    "no-heading",
    "unrestricted",
    "follow",
    "no-require-git",
    "with-filename",
    "vimgrep",
})
_GREP_LONG_VALUE_FLAGS = frozenset({"include", "exclude", "max-count"})
_GREP_RG_ONLY_LONG_VALUE_FLAGS = frozenset({
    "glob",
    "max-depth",
    "max-filesize",
    "ignore-file",
})

_GREP_MATCH_LINE = re.compile(r"^(?P<path>.+?):(?P<line>[1-9]\d*):(?P<text>.*)$")
_GREP_BINARY_LINE = re.compile(r"^Binary file (?P<path>.+?) matches$")
_GREP_MAX_PARSED_MATCHES = 200


def _split_shell(command: str) -> tuple[str, ...] | None:
    """Tokenize a shell command, or None when it is not a plain single command."""
    if "\n" in command or "`" in command or "$(" in command:
        return None
    return _tokenized(command)


@lru_cache(maxsize=1024)
def _tokenized(command: str) -> tuple[str, ...] | None:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    if any(
        token and all(character in _SHELL_OPERATOR_CHARS for character in token)
        for token in tokens
    ):
        return None
    return tuple(tokens)


@dataclass
class _GrepParseState:
    pattern: str | None = None
    paths: list[str] = field(default_factory=list)
    line_numbers: bool = False
    prefixes_path: bool = False


def _parse_grep_long_flag(
    token: str, is_rg: bool, state: _GrepParseState, index: int
) -> int | None:
    """Consume a `--flag[=value]` token; returns the next index or None."""
    name, has_value, _ = token[2:].partition("=")
    value_flags = _GREP_LONG_VALUE_FLAGS
    plain_flags = _GREP_LONG_FLAGS
    if is_rg:
        value_flags |= _GREP_RG_ONLY_LONG_VALUE_FLAGS
        plain_flags |= _GREP_RG_ONLY_LONG_FLAGS
    if name in value_flags:
        return index if has_value else index + 1
    if name in plain_flags:
        if name in {"line-number", "vimgrep"}:
            state.line_numbers = True
        if name == "with-filename":
            state.prefixes_path = True
        return index
    return None


def _parse_grep_short_flags(
    token: str, is_rg: bool, state: _GrepParseState, tokens: Sequence[str], index: int
) -> int | None:
    """Consume a `-abc` token; returns the next index or None."""
    chars = token[1:]
    position = 0
    while position < len(chars):
        flag = chars[position]
        position += 1
        if flag in _GREP_SHORT_VALUE_FLAGS:
            if position < len(chars):
                value = chars[position:]
                position = len(chars)
            else:
                if index >= len(tokens):
                    return None
                value = tokens[index]
                index += 1
            if flag == "e":
                if state.pattern is not None:
                    return None
                state.pattern = value
            continue
        if flag in _GREP_SHORT_FLAGS:
            if flag == "n":
                state.line_numbers = True
            continue
        if flag == "H":
            state.prefixes_path = True
            continue
        if flag == "r":
            # grep's -r is recursive and implies the path prefix. rg is
            # recursive by default and its -r is --replace (it takes a
            # value), so an rg invocation using it is not a plain search.
            if is_rg:
                return None
            state.prefixes_path = True
            continue
        if not is_rg and flag in _GREP_GREP_ONLY_SHORT_FLAGS:
            continue
        return None
    return index


def _parse_grep_invocation(command: str) -> _ShellGrep | None:
    """Recognize a plain `grep`/`rg <flags> <pattern> <path>` command.

    Conservative on purpose: only invocations whose output is guaranteed to be
    `path:line:content` lines are recognized. The harness pipes stdout, so both
    tools need `-n`/`--line-number` for line numbers. A path prefix needs
    `-r`/`-H` for grep, while rg prints it for directory searches (`-H`/
    `--with-filename` for a single file target). Unknown flags, context flags,
    invert-match, rg's `-r` (`--replace`), multiple `-e` patterns, and missing
    paths all fall back to the plain shell display.
    """
    words = command.split(maxsplit=1)
    if not words or Path(words[0].strip("\"'")).name not in {"grep", "rg"}:
        return None
    tokens = _split_shell(command)
    if not tokens:
        return None
    program = Path(tokens[0]).name
    if program not in {"grep", "rg"}:
        return None
    is_rg = program == "rg"
    state = _parse_grep_tokens(tokens, is_rg)
    if (
        state is None
        or not state.pattern
        or not state.paths
        or not state.line_numbers
        or not state.prefixes_path
    ):
        return None
    return _ShellGrep(
        pattern=state.pattern, path=state.paths[0] if len(state.paths) == 1 else "."
    )


def _rg_prefixes_path(paths: list[str]) -> bool:
    """Whether piped rg prints the path prefix for these targets by itself.

    rg prints the prefix for directory searches and multiple targets; a
    single file target needs -H/--with-filename.
    """
    return len(paths) > 1 or paths[0] in {".", ".."} or paths[0].endswith("/")


def _parse_grep_tokens(tokens: Sequence[str], is_rg: bool) -> _GrepParseState | None:
    # The harness runs commands with piped stdout, so rg's TTY defaults (line
    # numbers, path prefixes) are off: both tools must ask for them explicitly.
    state = _GrepParseState()
    index = 1
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token.startswith("--"):
            index = _parse_grep_long_flag(token, is_rg, state, index)
            if index is None:
                return None
            continue
        if token.startswith("-") and token != "-":
            index = _parse_grep_short_flags(token, is_rg, state, tokens, index)
            if index is None:
                return None
            continue
        if token == "-":
            return None
        if state.pattern is None:
            state.pattern = token
        else:
            state.paths.append(token)
    if (
        is_rg
        and not state.prefixes_path
        and state.paths
        and _rg_prefixes_path(state.paths)
    ):
        state.prefixes_path = True
    return state


def _parse_grep_stdout(stdout: str) -> tuple[list[FileSearchEffectMatch], bool]:
    """Parse `path:line:content` match lines; returns the matches and a capped flag."""
    matches: list[FileSearchEffectMatch] = []
    truncated = False
    for line in stdout.splitlines():
        if len(matches) >= _GREP_MAX_PARSED_MATCHES:
            truncated = True
            break
        found = _GREP_MATCH_LINE.match(line)
        if found is not None:
            matches.append(
                FileSearchEffectMatch(
                    path=found.group("path").removeprefix("./"),
                    line=int(found.group("line")),
                )
            )
            continue
        binary = _GREP_BINARY_LINE.match(line)
        if binary is not None:
            matches.append(
                FileSearchEffectMatch(path=binary.group("path").removeprefix("./"))
            )
    return matches, truncated


def _project_shell_grep(
    grep: _ShellGrep, display_roots: Sequence[Path]
) -> _ProjectedCall:
    pattern = grep.pattern
    message = f"'{pattern}'"
    searched = Path(os.path.normpath(grep.path))
    if grep.path != "." and searched not in display_roots[:1]:
        message += f" in {_display_path(grep.path, display_roots)}"
    semantic = FileSearchEffectDetail(
        tool_name="grep",
        input=FileSearchEffectInput(pattern=pattern, path=grep.path),
        display=EffectCallDisplay(
            summary=f"Grepping {message}",
            verb="Searching",
            message=message,
            settled_verb="Searched",
            settled_message=message,
            status_text="Searching files",
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        try:
            result = _ShellResult.model_validate(envelope.structured_content)
            transcript = ShellEffectOutput(
                stdout=result.stdout,
                stderr=result.stderr,
                output=result.output,
                truncated=result.was_truncated,
            ).transcript
            # grep/rg exit 1 means "no matches", not an error.
            is_error = result.returncode not in {0, 1}
            was_truncated = result.was_truncated
        except ValidationError:
            result = None
            transcript = str(envelope.structured_content.get("error", ""))
            is_error = True
            was_truncated = False
        stdout = result.stdout if result is not None else ""
        parsed, capped = _parse_grep_stdout(stdout)
        if (
            result is not None
            and result.returncode == 0
            and stdout.strip()
            and not parsed
        ):
            # The output shape did not match (e.g. a RIPGREP_CONFIG_PATH
            # override): fall back to the raw shell entry instead of
            # reporting "0 matches" for a search that did match.
            raise ValueError(f"unparseable grep output for {grep.pattern!r}")
        output = FileSearchEffectOutput(
            matches=stdout,
            match_count=len(parsed),
            was_truncated=was_truncated or capped,
            parsed_matches=parsed,
        )
        count = len(parsed)
        word = "match" if count == 1 else "matches"
        display = EffectResultDisplay(
            success=not is_error,
            verb="Searched",
            message=f"{pattern} ({count} {word})",
            suffix="(truncated)" if output.was_truncated else "",
        )
        return _completed_state(state, output, display, output_text=transcript)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def shell_approval_display(effect: EffectDetail) -> EffectCallDisplay | None:
    """How an approval prompt shows a shell call, or None for any other call."""
    if (
        not isinstance(effect, GenericEffectDetail)
        or _PATH_PROJECTORS.get(effect.tool_name) is not _project_shell
    ):
        return None
    try:
        arguments = _ShellArguments.model_validate(effect.input)
    except ValidationError:
        return None
    return _shell_call_display(arguments.command)


def _shell_call_display(command: str) -> EffectCallDisplay:
    return EffectCallDisplay(
        summary=f"bash: {command}",
        verb="Running",
        message=command,
        settled_verb="Ran",
        settled_message=command,
        status_text="Running command",
    )


def _project_shell(
    detail: GenericEffectDetail, display_roots: Sequence[Path]
) -> _ProjectedCall:
    arguments = _ShellArguments.model_validate(detail.input)
    grep = _parse_grep_invocation(arguments.command)
    if grep is not None:
        return _project_shell_grep(grep, display_roots)
    semantic = ShellEffectDetail(
        tool_name=detail.tool_name,
        input=ShellEffectInput(
            command=arguments.command, description=arguments.description
        ),
        display=_shell_call_display(arguments.command),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        try:
            result = _ShellResult.model_validate(envelope.structured_content)
            output = ShellEffectOutput(
                stdout=result.stdout,
                stderr=result.stderr,
                output=result.output,
                truncated=result.was_truncated,
            )
            output_text = output.transcript
            is_error = result.returncode != 0
        except ValidationError:
            output = ShellEffectOutput(
                stdout="", stderr=str(envelope.structured_content.get("error", ""))
            )
            output_text = output.stderr
            is_error = True
        display = EffectResultDisplay(
            success=not is_error, verb="Ran", message=arguments.command
        )
        return _completed_state(state, output, display, output_text=output_text)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_skill(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _SkillArguments.model_validate(detail.input)
    semantic = SkillEffectDetail(
        tool_name="skill",
        input=SkillEffectInput(name=arguments.name),
        display=EffectCallDisplay(
            summary=f"Loading skill: {arguments.name}",
            verb="Loading",
            message=f"skill: {arguments.name}",
            settled_verb="Loaded",
            settled_message=f"skill: {arguments.name}",
            status_text="Loading skill",
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        return state.model_copy(
            update={
                "output": None,
                "display": EffectResultDisplay(
                    success=True, verb="Loaded", message=f"skill: {arguments.name}"
                ),
            }
        )

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_sleep(detail: GenericEffectDetail) -> _ProjectedCall:
    # A sleep only runs inside a model-written script, which goes on with more
    # tool calls afterwards: say the script is still running, not that it idles.
    try:
        arguments = _SleepArguments.model_validate(detail.input)
    except ValidationError:
        return _project_labeled(
            detail, _ToolLabel("Script in progress", "", "Script waited")
        )
    duration = f"{arguments.seconds:g}s"
    semantic = detail.model_copy(
        update={
            "display": EffectCallDisplay(
                summary=f"Script in progress, next step in {duration}",
                verb="Script in progress,",
                message=f"next step in {duration}",
                settled_verb="Script waited",
                settled_message=duration,
                status_text="Script in progress",
            )
        }
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        # The Harness stamps the raw tool key into the settled result message.
        if state.display.message != detail.tool_name:
            return state
        display = state.display.model_copy(
            update={"verb": "Script waited", "message": duration}
        )
        return state.model_copy(update={"display": display})

    return _ProjectedCall(detail=semantic, project_result=project_result)


_SHORT_PROCESS_ID_LEN = 8


def _short_process_id(process_id: str) -> str:
    """Last characters of the process ID for display."""
    return (
        process_id[-_SHORT_PROCESS_ID_LEN:]
        if len(process_id) > _SHORT_PROCESS_ID_LEN
        else process_id
    )


def _process_call_display(
    verb: str,
    message: str,
    settled_verb: str,
    settled_message: str,
    *,
    status_text: str | None = None,
) -> EffectCallDisplay:
    summary = f"{verb} {message}".strip()
    return EffectCallDisplay(
        summary=summary,
        verb=verb,
        message=message,
        settled_verb=settled_verb,
        settled_message=settled_message,
        status_text=status_text or summary,
    )


def _process_detail(
    detail: GenericEffectDetail, display: EffectCallDisplay
) -> ProcessEffectDetail:
    return ProcessEffectDetail(
        tool_name=detail.tool_name, display=display, input=detail.input
    )


def _project_process_start(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _ProcessStartArguments.model_validate(detail.input)
    display = _process_call_display(
        "Starting",
        arguments.command,
        "Started",
        arguments.command,
        status_text="Starting process",
    )
    semantic = _process_detail(detail, display)

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _ProcessStartResult.model_validate(envelope.structured_content)
        suffix = f"({result.status})" if result.status else ""
        display = EffectResultDisplay(
            success=True, verb="Started", message=arguments.command, suffix=suffix
        )
        return _completed_state(
            state,
            _ProcessOutputEnvelope(
                tool_name="process.start",
                process_id=result.process_id,
                status=result.status,
            ),
            display,
        )

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_process_stop(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _ProcessStopArguments.model_validate(detail.input)
    short_id = _short_process_id(arguments.process_id)
    display = _process_call_display(
        "Stopping", f"process {short_id}", "Stopped", f"process {short_id}"
    )
    semantic = _process_detail(detail, display)

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _ProcessStopResult.model_validate(envelope.structured_content)
        display = EffectResultDisplay(
            success=True, verb="Stopped", message=f"process {short_id}"
        )
        return _completed_state(
            state,
            _ProcessOutputEnvelope(
                tool_name="process.stop",
                process_id=result.process_id,
                status=result.status,
                exit_code=result.exit_code,
            ),
            display,
        )

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_process_output(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _ProcessOutputArguments.model_validate(detail.input)
    short_id = _short_process_id(arguments.process_id)
    display = _process_call_display(
        "Reading output from", f"process {short_id}", "Read", f"process {short_id}"
    )
    semantic = _process_detail(detail, display)

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _ProcessOutputResult.model_validate(envelope.structured_content)
        byte_text = _format_bytes(result.bytes_available)
        suffix = "(truncated)" if result.has_more else ""
        display = EffectResultDisplay(
            success=True,
            verb="Read",
            message=f"{byte_text} from process {short_id}",
            suffix=suffix,
        )
        return _completed_state(
            state,
            _ProcessOutputEnvelope(
                tool_name="process.output",
                process_id=result.process_id,
                status=result.status,
                exit_code=result.exit_code,
                output=result.output or None,
                bytes_available=result.bytes_available,
                has_more=result.has_more,
                truncated_before=result.truncated_before,
            ),
            display,
            output_text=result.output or None,
        )

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_process_list(detail: GenericEffectDetail) -> _ProjectedCall:
    display = _process_call_display(
        "Listing", "background processes", "Listed", "background processes"
    )
    semantic = _process_detail(detail, display)

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _ProcessListResult.model_validate(envelope.structured_content)
        count = len(result.processes)
        word = "process" if count == 1 else "processes"
        display = EffectResultDisplay(
            success=True, verb="Listed", message=f"{count} background {word}"
        )
        processes_json = [
            cast(dict[str, JsonValue], item.model_dump(mode="json", by_alias=True))
            for item in result.processes
        ]
        return _completed_state(
            state,
            _ProcessOutputEnvelope(tool_name="process.list", processes=processes_json),
            display,
        )

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_process_write(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _ProcessWriteArguments.model_validate(detail.input)
    short_id = _short_process_id(arguments.process_id)
    display = _process_call_display(
        "Writing to", f"process {short_id}", "Wrote", f"process {short_id}"
    )
    semantic = _process_detail(detail, display)

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _ProcessWriteResult.model_validate(envelope.structured_content)
        byte_text = _format_bytes(result.bytes_written)
        display = EffectResultDisplay(
            success=True, verb="Wrote", message=f"{byte_text} to process {short_id}"
        )
        return _completed_state(
            state,
            _ProcessOutputEnvelope(
                tool_name="process.write",
                process_id=result.process_id,
                status=result.status,
                bytes_written=result.bytes_written,
            ),
            display,
        )

    return _ProjectedCall(detail=semantic, project_result=project_result)


_KB = 1024
_MB = 1024 * 1024


def _format_bytes(n: int) -> str:
    """Human-readable byte count."""
    if n < _KB:
        return f"{n}B"
    if n < _MB:
        return f"{n / _KB:.1f}KB"
    return f"{n / _MB:.1f}MB"


def _project_web_search(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _WebSearchArguments.model_validate(detail.input)
    query = arguments.query
    semantic = WebSearchEffectDetail(
        tool_name=detail.tool_name,
        input=WebSearchEffectInput(query=query),
        display=EffectCallDisplay(
            summary=f"Searching the web: {query!r}",
            verb="Searching",
            message=f"the web: {query!r}",
            settled_verb="Searched",
            settled_message=f"the web: {query!r}",
            status_text="Searching the web",
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _WebSearchResult.model_validate(envelope.structured_content)
        output = WebSearchEffectOutput(
            query=result.query,
            answer=result.answer,
            sources=[
                WebSearchEffectSource(title=s.title, url=s.url) for s in result.sources
            ],
        )
        source_count = len(result.sources)
        plural = "" if source_count == 1 else "s"
        display = EffectResultDisplay(
            success=True,
            verb="Searched",
            message=f"{result.query!r} ({source_count} source{plural})",
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_web_fetch(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _WebFetchArguments.model_validate(detail.input)
    url = arguments.url
    parsed = _url_domain(url)
    display_message = parsed
    if arguments.timeout is not None:
        display_message += f" (timeout {arguments.timeout}s)"
    semantic = WebFetchEffectDetail(
        tool_name=detail.tool_name,
        input=WebFetchEffectInput(url=url, timeout=arguments.timeout),
        display=EffectCallDisplay(
            summary=f"Fetching: {display_message}",
            verb="Fetching",
            message=display_message,
            settled_verb="Fetched",
            settled_message=display_message,
            status_text="Fetching URL",
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _WebFetchResult.model_validate(envelope.structured_content)
        output = WebFetchEffectOutput(
            url=result.url,
            content=result.content,
            content_type=result.content_type,
            was_truncated=result.was_truncated,
        )
        content_len = len(result.content)
        content_type = result.content_type.split(";")[0]
        display = EffectResultDisplay(
            success=True,
            verb="Fetched",
            message=f"{result.url} ({content_len:,} chars, {content_type})",
            suffix="(truncated)" if result.was_truncated else "",
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_connector_web_search(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _WebSearchArguments.model_validate(detail.input)
    query = arguments.query
    semantic = WebSearchEffectDetail(
        tool_name=detail.tool_name,
        input=WebSearchEffectInput(query=query),
        display=EffectCallDisplay(
            summary=f"Searching the web: {query!r}",
            verb="Searching",
            message=f"the web: {query!r}",
            settled_verb="Searched",
            settled_message=f"the web: {query!r}",
            status_text="Searching the web",
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        cards = [
            _ConnectorWebSearchCard.model_validate(card)
            for card in envelope.structured_content.values()
        ]
        sources = [
            WebSearchEffectSource(title=card.title, url=card.url)
            for card in sorted(cards, key=lambda card: card.rank)
        ]
        # The connector answers with cards, not a synthesized answer; the model
        # reads the cards, so there is no answer text to carry over.
        output = WebSearchEffectOutput(query=query, answer="", sources=sources)
        source_count = len(sources)
        plural = "" if source_count == 1 else "s"
        display = EffectResultDisplay(
            success=True,
            verb="Searched",
            message=f"{query!r} ({source_count} source{plural})",
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_connector_open_url(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _WebFetchArguments.model_validate(detail.input)
    url = arguments.url
    parsed = _url_domain(url)
    display_message = parsed
    if arguments.timeout is not None:
        display_message += f" (timeout {arguments.timeout}s)"
    semantic = WebFetchEffectDetail(
        tool_name=detail.tool_name,
        input=WebFetchEffectInput(url=url, timeout=arguments.timeout),
        display=EffectCallDisplay(
            summary=f"Fetching: {display_message}",
            verb="Fetching",
            message=display_message,
            settled_verb="Fetched",
            settled_message=display_message,
            status_text="Fetching URL",
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        page = _ConnectorOpenUrlPage.model_validate(envelope.structured_content)
        # The connector page carries no media type or truncation flag.
        output = WebFetchEffectOutput(
            url=page.url, content=page.content, content_type="", was_truncated=False
        )
        message = f"{page.url} ({len(page.content):,} chars)"
        display = EffectResultDisplay(
            success=True,
            verb="Fetched",
            message=message if page.can_open else page.url,
            suffix="" if page.can_open else "(unreadable)",
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_grep(
    detail: GenericEffectDetail, display_roots: Sequence[Path]
) -> _ProjectedCall:
    arguments = _GrepArguments.model_validate(detail.input)
    pattern = arguments.pattern
    message = f"'{pattern}'"
    searched = Path(os.path.normpath(arguments.path))
    if arguments.path != "." and searched not in display_roots[:1]:
        message += f" in {_display_path(arguments.path, display_roots)}"
    if arguments.max_matches is not None:
        message += f" (max {arguments.max_matches} matches)"
    if not arguments.use_default_ignore:
        message += " [no-ignore]"
    semantic = FileSearchEffectDetail(
        tool_name=detail.tool_name,
        input=FileSearchEffectInput(
            pattern=pattern, path=arguments.path, max_matches=arguments.max_matches
        ),
        display=EffectCallDisplay(
            summary=f"Grepping {message}",
            verb="Searching",
            message=message,
            settled_verb="Searched",
            settled_message=message,
            status_text="Searching files",
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _GrepResult.model_validate(envelope.structured_content)
        output = FileSearchEffectOutput(
            matches=result.matches,
            match_count=result.match_count,
            was_truncated=result.was_truncated,
            parsed_matches=result.parsed_matches,
        )
        count = result.match_count
        word = "match" if count == 1 else "matches"
        display = EffectResultDisplay(
            success=True,
            verb="Searched",
            message=f"{pattern} ({count} {word})" if pattern else f"({count} {word})",
            suffix="(truncated)" if result.was_truncated else "",
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_todo(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _TodoArguments.model_validate(detail.input)
    action = arguments.action
    if action == "read":
        display = EffectCallDisplay(
            summary="Reading todos",
            verb="Retrieving",
            message="todos",
            settled_verb="Retrieved",
            settled_message="todos",
            status_text="Managing todos",
        )
    elif action == "write":
        count = len(arguments.todos) if arguments.todos else 0
        display = EffectCallDisplay(
            summary=f"Writing {count} todos",
            verb="Updating",
            message=f"{count} todos",
            settled_verb="Updated",
            settled_message=f"{count} todos",
            status_text="Managing todos",
        )
    else:
        display = EffectCallDisplay(
            summary=f"Unknown action: {action}",
            verb="Running",
            message=f"unknown todo action: {action}",
            settled_verb="Ran",
            settled_message=f"unknown todo action: {action}",
            status_text="Managing todos",
        )
    semantic = TodoEffectDetail(
        tool_name=detail.tool_name,
        input=TodoEffectInput(action=action, todos=arguments.todos),
        display=display,
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _TodoResult.model_validate(envelope.structured_content)
        output = TodoEffectOutput(todos=result.todos)
        display = EffectResultDisplay(
            success=True, verb=result.verb, message=f"{result.total_count} todos"
        )
        return _completed_state(state, output, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _cron_schedule(interval_seconds: int | None, cron: str | None) -> str:
    if (interval_seconds is None) == (cron is None):
        raise ValueError("A scheduled prompt must have exactly one schedule")
    if interval_seconds is None:
        return f"cron {cron} (local time)"
    parts = []
    for divisor, unit in (
        (86400, "day"),
        (3600, "hour"),
        (60, "minute"),
        (1, "second"),
    ):
        count, interval_seconds = divmod(interval_seconds, divisor)
        if count:
            parts.append(f"{count} {unit}{'s' if count != 1 else ''}")
    return f"every {' '.join(parts)}"


def _cron_prompt_summary(prompt: str) -> str:
    # The prompt's first line is the loop's title.
    return " ".join(prompt.strip().split("\n", 1)[0].split())[:100]


def _cron_result_text(result: _CronResult, *, action: str) -> str:
    if action == "clear":
        count = result.cleared_count
        return (
            result.message
            if count is None
            else f"Cleared {count} scheduled loop{'s' if count != 1 else ''}"
        )
    if not result.loops:
        return "No scheduled prompts."
    sections = []
    for loop in result.loops:
        schedule = _cron_schedule(loop.interval_seconds, loop.cron)
        prompt = loop.prompt.replace("\n", "\n  ")
        lines = [f"Prompt: {prompt}", f"Schedule: {schedule}"]
        if action != "cancel" and loop.paused:
            lines.append("Next run: paused")
        elif action != "cancel":
            try:
                next_run = datetime.fromtimestamp(loop.next_fire_at).astimezone()
            except (OverflowError, OSError) as exc:
                raise ValueError("Invalid scheduled prompt timestamp") from exc
            lines.append(f"Next run: {next_run:%Y-%m-%d %H:%M:%S %Z}")
        lines.append(f"ID: {loop.id}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def _project_cron(detail: GenericEffectDetail) -> _ProjectedCall:
    args = CronArgs.model_validate(detail.input).root
    match args.action:
        case "schedule":
            verb, settled = "Scheduling", "Scheduled"
            message = f"{_cron_schedule(args.interval_seconds, None)}: {_cron_prompt_summary(args.prompt)}"
        case "schedule_cron":
            verb, settled = "Scheduling", "Scheduled"
            message = f"{_cron_schedule(None, args.cron)}: {_cron_prompt_summary(args.prompt)}"
        case "update":
            verb, settled, message = (
                "Updating",
                "Updated",
                f"scheduled prompt {args.id}",
            )
        case "list":
            verb, settled, message = "Listing", "Listed", "scheduled prompts"
        case "cancel":
            verb, settled, message = (
                "Cancelling",
                "Cancelled",
                f"scheduled prompt {args.id}",
            )
        case "clear":
            verb, settled, message = "Clearing", "Cleared", "scheduled prompts"
    display = EffectCallDisplay(
        summary=f"{verb} {message}",
        verb=verb,
        message=message,
        settled_verb=settled,
        settled_message=message,
        status_text=f"{verb} recurring prompts",
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _CronResult.model_validate(envelope.structured_content)
        settled_message = message
        if args.action == "list":
            count = len(result.loops)
            settled_message = f"{count} scheduled prompt{'s' if count != 1 else ''}"
        elif args.action == "cancel" and result.loops:
            settled_message = _cron_prompt_summary(result.loops[0].prompt)
        elif args.action == "clear":
            count = result.cleared_count
            settled_message = (
                "scheduled prompts"
                if count is None
                else f"{count} scheduled loop{'s' if count != 1 else ''}"
            )
        body = _cron_result_text(result, action=args.action)
        return state.model_copy(
            update={
                "display": state.display.model_copy(
                    update={"verb": settled, "message": settled_message}
                ),
                "output": body,
                "output_text": body,
            }
        )

    return _ProjectedCall(
        detail=detail.model_copy(update={"display": display}),
        project_result=project_result,
    )


# `update_goal` statuses, as the header reads them.
_GOAL_STATUS_VERBS: dict[str, tuple[str, str]] = {
    "complete": ("Completing", "Completed"),
    "blocked": ("Marking", "Marked"),
    "paused": ("Pausing", "Paused"),
}


def _goal_objective_summary(objective: str) -> str:
    # Uncut, like the "Goal set" notice: the client fits it to the terminal width.
    return " ".join(objective.split())


def _project_goal(detail: GenericEffectDetail) -> _ProjectedCall:
    """Headers for the goal tools: the model reads, creates or ends the goal."""
    arguments = detail.input if isinstance(detail.input, dict) else {}
    match detail.tool_name:
        case "vibe.get_goal":
            verb, settled, message = "Reading", "Read", "the goal"
        case "vibe.create_goal":
            objective = arguments.get("objective")
            if not isinstance(objective, str) or not objective.strip():
                raise ValueError("create_goal names no objective")
            verb, settled = "Setting", "Set"
            message = f"goal: {_goal_objective_summary(objective)}"
        case _:
            status = arguments.get("status")
            if not isinstance(status, str) or status not in _GOAL_STATUS_VERBS:
                raise ValueError(f"unknown goal status: {status}")
            verb, settled = _GOAL_STATUS_VERBS[status]
            message = "the goal blocked" if status == "blocked" else "the goal"
    display = EffectCallDisplay(
        summary=f"{verb} {message}",
        verb=verb,
        message=message,
        settled_verb=settled,
        settled_message=message,
        status_text=f"{verb} {message}",
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        return state.model_copy(
            update={
                "display": state.display.model_copy(
                    update={"verb": settled, "message": message}
                )
            }
        )

    return _ProjectedCall(
        detail=detail.model_copy(update={"display": display}),
        project_result=project_result,
    )


_SCRATCHPAD_VERBS: dict[str, tuple[str, str]] = {
    "list": ("Listing", "Listed"),
    "read": ("Reading", "Read"),
    "write": ("Saving", "Saved"),
}


# An action outside these three is not a scratchpad call this surface knows, so
# `_project_call` catches the error and the entry stays generic.
def _scratchpad_input(arguments: _ScratchpadArguments) -> ScratchpadEffectInput:
    match arguments.action:
        case "list":
            return ScratchpadListInput()
        case "read":
            if arguments.path is None:
                raise ValueError("a scratchpad read names no file")
            return ScratchpadReadInput(path=arguments.path)
        case "write":
            if arguments.path is None or arguments.content is None:
                raise ValueError("a scratchpad write has no file or no note")
            return ScratchpadWriteInput(path=arguments.path, content=arguments.content)
        case _:
            raise ValueError(f"unknown scratchpad action: {arguments.action}")


def _project_scratchpad(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = _ScratchpadArguments.model_validate(detail.input)
    semantic_input = _scratchpad_input(arguments)
    verb, settled_verb = _SCRATCHPAD_VERBS[semantic_input.action]
    noun = (
        "the scratchpad"
        if isinstance(semantic_input, ScratchpadListInput)
        else semantic_input.path
    )
    display = EffectCallDisplay(
        summary=f"{verb} {noun}",
        verb=verb,
        message=noun,
        settled_verb=settled_verb,
        settled_message=noun,
        status_text="Using the scratchpad",
    )
    semantic = ScratchpadEffectDetail(
        tool_name=detail.tool_name, input=semantic_input, display=display
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = _ScratchpadResult.model_validate(envelope.structured_content)
        settled = result.path or f"{len(result.files)} files"
        # The executor does not echo a write's note back, so it comes from the call.
        content = (
            semantic_input.content
            if isinstance(semantic_input, ScratchpadWriteInput)
            else result.content
        )
        output = ScratchpadEffectOutput(
            path=result.path, content=content, files=result.files
        )
        return state.model_copy(
            update={
                "display": state.display.model_copy(
                    update={"verb": result.verb, "message": settled}
                ),
                "output": cast(
                    JsonValue,
                    output.model_dump(mode="json", by_alias=True, exclude_none=False),
                ),
            }
        )

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _replaced_content(envelope: _ToolResultEnvelope) -> str | None:
    """What the write replaced, absent for a creation or an unreadable file."""
    if envelope.meta is None:
        return None
    annotation = envelope.meta.get(_WRITE_FILE_ANNOTATION_KEY)
    if annotation is not None:
        return _WriteFileAnnotations.model_validate(annotation).previous_content
    return _TargetPreviousContent.model_validate(envelope.meta).previous_content


def _edit_annotations(
    envelope: _ToolResultEnvelope, warnings: Sequence[str], arguments: _EditArguments
) -> tuple[list[_EditPreview], str | None]:
    """An edit's diff blocks and the text it replaced.

    The blocks are empty when the target runtime truncated its preview: partial
    blocks would show part of the change, and a rewind without the replaced
    text would undo only that part. The target runtime then often sends no
    annotation at all.
    """
    meta = envelope.meta or {}
    annotation = meta.get(_SEARCH_REPLACE_ANNOTATION_KEY)
    if annotation is not None:
        local = _EditAnnotations.model_validate(annotation)
        return local.blocks, local.previous_content
    if _TARGET_PREVIEW_TRUNCATED_WARNING in warnings:
        return [], _TargetPreviousContent.model_validate(meta).previous_content
    target = _TargetEditAnnotations.model_validate(meta)
    if not target.blocks:
        raise ValueError("edit result has no diff blocks")
    blocks = _with_context_lines(
        target.blocks, target.previous_content, _call_change(arguments)
    )
    bare_removals = [not block.new_lines for block in blocks]
    if (
        target.previous_content is None
        and any(bare_removals)
        and not all(bare_removals)
    ):
        # Without the replaced text a rewind undoes the blocks by position, and
        # it skips a block with no new lines: it would undo the other blocks
        # alone. The call's strings show the change and give it no position.
        return [], None
    return blocks, target.previous_content


@dataclass(frozen=True)
class _CallChange:
    """An edit call that only inserts or only removes whole lines.

    ``old_lines`` are the lines the call matches. ``changed`` are the lines it
    puts in (an insertion) or takes out (a removal), right after
    ``old_lines[:index]``. All use ``\\n`` line breaks. ``line_after`` tells
    whether the call kept a line after the change.
    """

    old_lines: list[str]
    changed: list[str]
    index: int
    insertion: bool
    line_after: bool


def _call_change(arguments: _EditArguments) -> _CallChange | None:
    """The call's insertion or removal, aligned as the target runtime aligns it:
    after the lines both strings start with. None when the call does both.

    The alignment is exact only when the call kept a line after the change
    (``line_after``): at the end of the match, the Runtime also skips the file
    lines past it that equal the changed ones, so the change can sit lower than
    the call tells.
    """
    old = _lf(arguments.old_string).splitlines(keepends=True)
    new = _lf(arguments.new_string).splitlines(keepends=True)
    insertion = len(new) > len(old)
    longer, shorter = (new, old) if insertion else (old, new)
    index = 0
    while index < len(shorter) and shorter[index] == longer[index]:
        index += 1
    changed = longer[index : len(longer) - (len(shorter) - index)]
    if not changed or [*shorter[:index], *changed, *shorter[index:]] != longer:
        return None
    return _CallChange(
        old_lines=old,
        changed=changed,
        index=index,
        insertion=insertion,
        line_after=index < len(shorter),
    )


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _with_context_lines(
    blocks: list[_EditPreview], previous_content: str | None, call: _CallChange | None
) -> list[_EditPreview]:
    """The target runtime's blocks, each one-sided block given a line of context.

    The target runtime leaves unchanged lines out of its blocks, so a block
    that only adds lines has no old lines, and one that only removes lines has
    no new lines. Such a block takes the unchanged line next to it on both
    sides (:func:`_with_context_line`), as a local runtime edit shows the text
    it matched: no side of the diff is empty.

    An insertion's ``old_start_line`` names the line before it, as a unified
    diff does; it is first moved to where its lines land in the file before
    the edit: its ``new_start_line`` less the lines the earlier blocks added.
    A removal's ``new_start_line`` names the line before it in the edited
    file; it moves to the line after it when that line is the context.
    """
    lines = (
        None if previous_content is None else previous_content.splitlines(keepends=True)
    )
    anchored: list[_EditPreview] = []
    added = 0
    for block in blocks:
        if block.new_start_line is not None and bool(block.old_lines) != bool(
            block.new_lines
        ):
            if not block.old_lines:
                block = block.model_copy(
                    update={"old_start_line": max(1, block.new_start_line - added)}
                )
            block = _with_context_line(block, lines, call, added=added)
        anchored.append(block)
        added += len(block.new_lines) - len(block.old_lines)
    return anchored


def _with_context_line(
    block: _EditPreview,
    lines: list[str] | None,
    call: _CallChange | None,
    *,
    added: int,
) -> _EditPreview:
    """A one-sided block with the unchanged line next to it on both sides.

    The line is the one before the changed lines, or the one after them when
    the call changed the start of what it matched or the change starts the
    file. It comes from the replaced text, numbered as the Runtime numbers
    lines (Python's line breaks, the BOM aside), else from the call's matched
    lines, with the file's line ending, but only when the call kept a line
    after the change (otherwise the Runtime may have moved the change down past
    equal lines, and a context line in the wrong place would make a rewind
    undo some hunks and not others) and only when the line is whole: not the
    first matched line before the change, nor a last one without a line
    break. The block stays bare when neither gives the line. ``added`` counts
    the lines the earlier blocks added.
    """
    insertion = not block.old_lines
    changed = block.new_lines if insertion else block.old_lines
    start = block.old_start_line
    new_start = block.new_start_line or start
    after = start == 1 or (call is not None and call.index == 0)
    # The line after the change, counted in the file before the edit.
    after_line = start if insertion else start + len(changed)
    # The call's own line next to the change, when the call is this change.
    call_index: int | None = None
    if (
        call is not None
        and call.insertion == insertion
        and [_lf(line) for line in changed] == call.changed
    ):
        if not after:
            call_index = call.index - 1
        else:
            call_index = call.index if insertion else call.index + len(call.changed)
        if not 0 <= call_index < len(call.old_lines):
            # The call matched no unchanged line: a local runtime edit shows
            # none either.
            return block
    context: str | None = None
    if lines is not None:
        index = after_line - 1 if after else start - 2
        if 0 <= index < len(lines):
            line = lines[index]
            context = line.removeprefix("\ufeff") if index == 0 else line
    elif call is not None and call_index is not None and call.line_after:
        context = _whole_call_line(
            call, call_index, after_insertion=after and insertion
        )
        if context is not None:
            context = context.removesuffix("\n") + _line_break(changed[-1])
    # The line before the change, or the change before the line, must end in a
    # line break, or the lines would join.
    if context is None or not _line_break(changed[-1] if after else context):
        return block
    if after:
        return block.model_copy(
            update={
                # A removal's context line follows the earlier blocks' changes.
                "new_start_line": new_start if insertion else start + added,
                "old_lines": [*block.old_lines, context],
                "new_lines": [*block.new_lines, context],
            }
        )
    return block.model_copy(
        update={
            "old_start_line": start - 1,
            "new_start_line": new_start - 1 if insertion else new_start,
            "old_lines": [context, *block.old_lines],
            "new_lines": [context, *block.new_lines],
        }
    )


def _whole_call_line(
    call: _CallChange, index: int, *, after_insertion: bool
) -> str | None:
    """The call's matched line at ``index``, when it is a whole file line.

    The match can start or end mid-line, so the line must end in a line
    break and follow one: from the call, or from lines inserted before it,
    which add no line of their own unless the match starts a line. A partial
    line does not sit in the file, and a rewind of a replace_all would undo
    the sites where the line is whole and skip the others.
    """
    line = call.old_lines[index]
    if not line.endswith("\n") or (index == 0 and not after_insertion):
        return None
    return line


def _line_break(line: str) -> str:
    """The line break ending ``line``, empty when it has none."""
    return line[len(line.splitlines()[0]) :] if line else ""


def _completed_state(
    state: CompletedEffectState,
    output: BaseModel | None,
    display: EffectResultDisplay,
    *,
    output_text: str | None = None,
) -> CompletedEffectState:
    # Semantic projection rebuilds display from scratch, so whatever rode in on
    # the incoming effect has to be carried over. Sessions written before the
    # note had its own field still keep it in `warnings`; carry those too rather
    # than dropping the explanation when an old session is replayed.
    carried = [w for w in state.display.warnings if w not in display.warnings]
    carry: dict[str, object] = {}
    if state.display.approval_note is not None:
        carry["approval_note"] = state.display.approval_note
    if carried:
        carry["warnings"] = [*display.warnings, *carried]
    if carry:
        display = display.model_copy(update=carry)
    update: dict[str, object] = {
        "output": None
        if output is None
        else cast(
            JsonValue, output.model_dump(mode="json", by_alias=True, exclude_none=False)
        ),
        "display": display,
    }
    if output_text is not None:
        update["output_text"] = output_text
    return state.model_copy(update=update)


def _display_offset(offset: int) -> int | None:
    if offset == 0:
        return None
    return offset + 1 if offset > 0 else offset


def _url_domain(url: str) -> str:
    """Extract the netloc for display, falling back to a truncated URL."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.netloc or url[:50]


def _file_display(
    active_verb: Literal["Editing", "Reading", "Writing"],
    settled_verb: Literal["Created", "Edited", "Read"],
    path: str,
    *,
    content: str | None = None,
) -> EffectCallDisplay:
    return EffectCallDisplay(
        summary=f"{active_verb} {path}",
        content=content,
        verb="Creating" if active_verb == "Writing" else active_verb,
        message=path,
        settled_verb=settled_verb,
        settled_message=path,
        status_text=f"{active_verb} file",
    )


@dataclass(frozen=True, slots=True)
class _ToolLabel:
    """A human-readable header for a Unified tool that carries no rich projection.

    The Harness reports these tools under their namespaced key (``ui``,
    ``self``, ``subagent``, ``process``, ``connector_*``); the raw key is a
    routing detail, not a label a person should read. We keep ``tool_name``
    untouched (identity and telemetry still key on it) and only rewrite the
    presentation ``display``, mirroring the wording the legacy tool
    presentations use.
    """

    verb: str
    noun: str
    settled_verb: str

    @property
    def _summary(self) -> str:
        return f"{self.verb} {self.noun}".strip()

    def call_display(self) -> EffectCallDisplay:
        # An empty noun means "verb only": keep the message as "" so the header
        # renders the verb alone. A None message makes the TUI fall back to the
        # summary, which would duplicate the verb ("Sleeping Sleeping").
        return EffectCallDisplay(
            summary=self._summary,
            verb=self.verb,
            message=self.noun,
            settled_verb=self.settled_verb,
            settled_message=self.noun,
            status_text=self._summary,
        )


# Namespaced builtins and connector tools the Harness runs without a semantic
# projection. Keyed by the exact Unified tool key; anything absent stays generic
# and unchanged so unknown connector/MCP tools keep their reported presentation.
#
# Connector tool keys follow the ``connector_<name>.<function>`` convention.
# Labels mirror the verb/noun pattern of the builtin entries above.
_TOOL_LABELS: dict[str, _ToolLabel] = {
    # ── Built-in harness tools ──────────────────────────────────────────
    "ui.ask_user_question": _ToolLabel("Asking", "a question", "Asked"),
    # The model waits for its subagents or background processes, not for the
    # user: a message the user sends joins the waiting turn.
    "self.wait": _ToolLabel("Waiting", "for background work", "Waited"),
    "agents.list_configs": _ToolLabel("Listing", "subagent configs", "Listed"),
    "agents.list": _ToolLabel("Listing", "subagents", "Listed"),
    "agents.send_message": _ToolLabel("Sending", "a message to a subagent", "Sent"),
    "agents.interrupt": _ToolLabel("Interrupting", "a subagent", "Interrupted"),
    # Deprecated: pre-rename "subagent.*" spellings, kept only so persisted
    # sessions keep their labels. Use the "agents.*" keys above; "wait" and
    # "stop" were retired ("stop" without a replacement).
    "subagent.list": _ToolLabel("Listing", "subagents", "Listed"),
    "subagent.wait": _ToolLabel("Waiting", "for a subagent", "Waited"),
    "subagent.send_message": _ToolLabel("Sending", "a message to a subagent", "Sent"),
    "subagent.interrupt": _ToolLabel("Interrupting", "a subagent", "Interrupted"),
    "subagent.stop": _ToolLabel("Stopping", "a subagent", "Stopped"),
    # ── GitHub App connector ────────────────────────────────────────────
    "connector_github_app.add_comment_to_pending_review": _ToolLabel(
        "Adding", "a review comment", "Added"
    ),
    "connector_github_app.add_issue_comment": _ToolLabel(
        "Commenting", "on an issue", "Commented"
    ),
    "connector_github_app.add_reply_to_pull_request_comment": _ToolLabel(
        "Replying", "to a pull request comment", "Replied"
    ),
    "connector_github_app.create_branch": _ToolLabel("Creating", "a branch", "Created"),
    "connector_github_app.create_or_update_file": _ToolLabel(
        "Creating", "or updating a file", "Created"
    ),
    "connector_github_app.create_pull_request": _ToolLabel(
        "Creating", "a pull request", "Created"
    ),
    "connector_github_app.create_repository": _ToolLabel(
        "Creating", "a repository", "Created"
    ),
    "connector_github_app.delete_file": _ToolLabel("Deleting", "a file", "Deleted"),
    "connector_github_app.fork_repository": _ToolLabel(
        "Forking", "a repository", "Forked"
    ),
    "connector_github_app.get_commit": _ToolLabel("Reading", "a commit", "Read"),
    "connector_github_app.get_file_contents": _ToolLabel(
        "Reading", "file contents", "Read"
    ),
    "connector_github_app.get_label": _ToolLabel("Reading", "a label", "Read"),
    "connector_github_app.get_latest_release": _ToolLabel(
        "Reading", "the latest release", "Read"
    ),
    "connector_github_app.get_me": _ToolLabel("Reading", "GitHub profile", "Read"),
    "connector_github_app.get_release_by_tag": _ToolLabel(
        "Reading", "a release by tag", "Read"
    ),
    "connector_github_app.get_tag": _ToolLabel("Reading", "a tag", "Read"),
    "connector_github_app.get_team_members": _ToolLabel(
        "Reading", "team members", "Read"
    ),
    "connector_github_app.get_teams": _ToolLabel("Reading", "teams", "Read"),
    "connector_github_app.issue_read": _ToolLabel("Reading", "an issue", "Read"),
    "connector_github_app.issue_write": _ToolLabel("Writing", "an issue", "Wrote"),
    "connector_github_app.list_branches": _ToolLabel("Listing", "branches", "Listed"),
    "connector_github_app.list_commits": _ToolLabel("Listing", "commits", "Listed"),
    "connector_github_app.list_issue_fields": _ToolLabel(
        "Listing", "issue fields", "Listed"
    ),
    "connector_github_app.list_issue_types": _ToolLabel(
        "Listing", "issue types", "Listed"
    ),
    "connector_github_app.list_issues": _ToolLabel("Listing", "issues", "Listed"),
    "connector_github_app.list_pull_requests": _ToolLabel(
        "Listing", "pull requests", "Listed"
    ),
    "connector_github_app.list_releases": _ToolLabel("Listing", "releases", "Listed"),
    "connector_github_app.list_repository_collaborators": _ToolLabel(
        "Listing", "repository collaborators", "Listed"
    ),
    "connector_github_app.list_tags": _ToolLabel("Listing", "tags", "Listed"),
    "connector_github_app.merge_pull_request": _ToolLabel(
        "Merging", "a pull request", "Merged"
    ),
    "connector_github_app.pull_request_read": _ToolLabel(
        "Reading", "a pull request", "Read"
    ),
    "connector_github_app.pull_request_review_write": _ToolLabel(
        "Writing", "a pull request review", "Wrote"
    ),
    "connector_github_app.push_files": _ToolLabel("Pushing", "files", "Pushed"),
    "connector_github_app.request_copilot_review": _ToolLabel(
        "Requesting", "a Copilot review", "Requested"
    ),
    "connector_github_app.run_secret_scanning": _ToolLabel(
        "Scanning", "for secrets", "Scanned"
    ),
    "connector_github_app.search_code": _ToolLabel("Searching", "code", "Searched"),
    "connector_github_app.search_commits": _ToolLabel(
        "Searching", "commits", "Searched"
    ),
    "connector_github_app.search_issues": _ToolLabel("Searching", "issues", "Searched"),
    "connector_github_app.search_pull_requests": _ToolLabel(
        "Searching", "pull requests", "Searched"
    ),
    "connector_github_app.search_repositories": _ToolLabel(
        "Searching", "repositories", "Searched"
    ),
    "connector_github_app.search_users": _ToolLabel("Searching", "users", "Searched"),
    "connector_github_app.sub_issue_write": _ToolLabel(
        "Writing", "a sub-issue", "Wrote"
    ),
    "connector_github_app.update_pull_request": _ToolLabel(
        "Updating", "a pull request", "Updated"
    ),
    "connector_github_app.update_pull_request_branch": _ToolLabel(
        "Updating", "a pull request branch", "Updated"
    ),
    # ── Google Calendar connector ───────────────────────────────────────
    "connector_google_calendar.create_event": _ToolLabel(
        "Creating", "a calendar event", "Created"
    ),
    "connector_google_calendar.delete_event": _ToolLabel(
        "Deleting", "a calendar event", "Deleted"
    ),
    "connector_google_calendar.get_event": _ToolLabel(
        "Reading", "a calendar event", "Read"
    ),
    "connector_google_calendar.list_calendars": _ToolLabel(
        "Listing", "calendars", "Listed"
    ),
    "connector_google_calendar.list_events": _ToolLabel(
        "Listing", "calendar events", "Listed"
    ),
    "connector_google_calendar.respond_to_event": _ToolLabel(
        "Responding", "to a calendar event", "Responded"
    ),
    "connector_google_calendar.update_event": _ToolLabel(
        "Updating", "a calendar event", "Updated"
    ),
    # ── Google Drive connector ───────────────────────────────────────────
    "connector_google_drive_mcp.copy_file": _ToolLabel(
        "Copying", "a Drive file", "Copied"
    ),
    "connector_google_drive_mcp.create_file": _ToolLabel(
        "Creating", "a Drive file", "Created"
    ),
    "connector_google_drive_mcp.download_file_content": _ToolLabel(
        "Downloading", "a Drive file", "Downloaded"
    ),
    "connector_google_drive_mcp.get_file_metadata": _ToolLabel(
        "Reading", "Drive file metadata", "Read"
    ),
    "connector_google_drive_mcp.get_file_permissions": _ToolLabel(
        "Reading", "Drive file permissions", "Read"
    ),
    "connector_google_drive_mcp.list_recent_files": _ToolLabel(
        "Listing", "recent Drive files", "Listed"
    ),
    "connector_google_drive_mcp.read_file_content": _ToolLabel(
        "Reading", "a Drive file", "Read"
    ),
    "connector_google_drive_mcp.search_files": _ToolLabel(
        "Searching", "Drive files", "Searched"
    ),
    # ── Document Library connector ──────────────────────────────────────
    "connector_document_library.library_search": _ToolLabel(
        "Searching", "documents", "Searched"
    ),
    "connector_document_library.library_list_documents": _ToolLabel(
        "Listing", "documents", "Listed"
    ),
    "connector_document_library.open_library_result": _ToolLabel(
        "Opening", "a document", "Opened"
    ),
    "connector_document_library.library_fetch": _ToolLabel(
        "Fetching", "a document", "Fetched"
    ),
    "connector_document_library.library_open_image": _ToolLabel(
        "Opening", "an image", "Opened"
    ),
    # ── Mistral AI connector ────────────────────────────────────────────
    "connector_mistral_ai.delete_skill": _ToolLabel("Deleting", "a skill", "Deleted"),
    "connector_mistral_ai.list_skills": _ToolLabel("Listing", "skills", "Listed"),
    "connector_mistral_ai.read_skill": _ToolLabel("Reading", "a skill", "Read"),
    "connector_mistral_ai.read_skill_asset": _ToolLabel(
        "Reading", "a skill asset", "Read"
    ),
    "connector_mistral_ai.search_workspace_members": _ToolLabel(
        "Searching", "workspace members", "Searched"
    ),
    "connector_mistral_ai.set_skill_sharing": _ToolLabel(
        "Setting", "skill sharing", "Set"
    ),
    "connector_mistral_ai.write_skill": _ToolLabel("Writing", "a skill", "Wrote"),
    # ── Slack connector ─────────────────────────────────────────────────
    "connector_slack.slack_add_reaction": _ToolLabel(
        "Adding", "a Slack reaction", "Added"
    ),
    "connector_slack.slack_create_canvas": _ToolLabel(
        "Creating", "a Slack canvas", "Created"
    ),
    "connector_slack.slack_create_conversation": _ToolLabel(
        "Creating", "a Slack conversation", "Created"
    ),
    "connector_slack.slack_get_reactions": _ToolLabel(
        "Reading", "Slack reactions", "Read"
    ),
    "connector_slack.slack_list_channel_members": _ToolLabel(
        "Listing", "Slack channel members", "Listed"
    ),
    "connector_slack.slack_read_canvas": _ToolLabel(
        "Reading", "a Slack canvas", "Read"
    ),
    "connector_slack.slack_read_channel": _ToolLabel(
        "Reading", "a Slack channel", "Read"
    ),
    "connector_slack.slack_read_file": _ToolLabel("Reading", "a Slack file", "Read"),
    "connector_slack.slack_read_thread": _ToolLabel(
        "Reading", "a Slack thread", "Read"
    ),
    "connector_slack.slack_read_user_profile": _ToolLabel(
        "Reading", "a Slack user profile", "Read"
    ),
    "connector_slack.slack_schedule_message": _ToolLabel(
        "Scheduling", "a Slack message", "Scheduled"
    ),
    "connector_slack.slack_search_channels": _ToolLabel(
        "Searching", "Slack channels", "Searched"
    ),
    "connector_slack.slack_search_emojis": _ToolLabel(
        "Searching", "Slack emojis", "Searched"
    ),
    "connector_slack.slack_search_public": _ToolLabel(
        "Searching", "public Slack messages", "Searched"
    ),
    "connector_slack.slack_search_public_and_private": _ToolLabel(
        "Searching", "Slack messages", "Searched"
    ),
    "connector_slack.slack_search_users": _ToolLabel(
        "Searching", "Slack users", "Searched"
    ),
    "connector_slack.slack_send_message": _ToolLabel(
        "Sending", "a Slack message", "Sent"
    ),
    "connector_slack.slack_send_message_draft": _ToolLabel(
        "Drafting", "a Slack message", "Drafted"
    ),
    "connector_slack.slack_update_canvas": _ToolLabel(
        "Updating", "a Slack canvas", "Updated"
    ),
    # ── Web Search connector ─────────────────────────────────────────────
    "connector_web_search.finance_search": _ToolLabel(
        "Searching", "financial data", "Searched"
    ),
    "connector_web_search.news_search": _ToolLabel("Searching", "news", "Searched"),
    "connector_web_search.open_url": _ToolLabel("Opening", "a URL", "Opened"),
    "connector_web_search.weather_search": _ToolLabel(
        "Searching", "weather", "Searched"
    ),
    "connector_web_search.web_search": _ToolLabel("Searching", "the web", "Searched"),
    # ── Weather and Finance connectors ──────────────────────────────────
    "connector_finance.finance_search": _ToolLabel(
        "Searching", "financial data", "Searched"
    ),
    "connector_weather.weather_search": _ToolLabel("Searching", "weather", "Searched"),
}


def _project_ask_user_question(detail: GenericEffectDetail) -> _ProjectedCall:
    arguments = UserQuestionRequest.model_validate(detail.input)
    question_text = (
        arguments.questions[0].question
        if len(arguments.questions) == 1
        else f"{len(arguments.questions)} questions"
    )
    semantic = UserQuestionEffectDetail(
        tool_name=detail.tool_name,
        input=arguments,
        display=EffectCallDisplay(
            summary=f"Asking: {question_text}",
            verb="Asking",
            message=question_text,
            settled_verb="Asked",
            settled_message=question_text,
            status_text="Waiting for user input",
        ),
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        envelope = _ToolResultEnvelope.model_validate(state.output)
        result = UserQuestionResult.model_validate(envelope.structured_content)
        if result.cancelled:
            display = EffectResultDisplay(
                success=False, verb="Cancelled", message="by user"
            )
        else:
            parts = [
                f'"{a.question}" → {"(Other) " if a.is_other else ""}{a.answer}'
                for a in result.answers
            ]
            display = EffectResultDisplay(
                success=True, verb="Answered", message=" · ".join(parts)
            )
        return _completed_state(state, result, display)

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _project_labeled(detail: GenericEffectDetail, label: _ToolLabel) -> _ProjectedCall:
    semantic = detail.model_copy(update={"display": label.call_display()})

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        # The Harness stamps the raw tool key into the settled result message;
        # swap it for the human wording, leaving any real result text intact.
        if state.display.message != detail.tool_name:
            return state
        display = state.display.model_copy(
            update={"verb": label.settled_verb, "message": label.noun}
        )
        return state.model_copy(update={"display": display})

    return _ProjectedCall(detail=semantic, project_result=project_result)


def _pull_request_name(pull_request: str) -> str:
    # The card is what catches a pull request of another repository, so a URL
    # keeps its repository in the name.
    try:
        reference = parse_pull_request_reference(pull_request)
    except PullRequestToolError:
        return pull_request.strip()
    if reference.owner is None or reference.repo is None:
        return f"#{reference.number}"
    if reference.host != "github.com":
        return pull_request.strip()
    return f"{reference.owner}/{reference.repo}#{reference.number}"


def _project_pull_request_switch(
    detail: GenericEffectDetail, *, switch: str
) -> _ProjectedCall:
    arguments = detail.input if isinstance(detail.input, dict) else {}
    pull_request = arguments.get("pull_request")
    if pull_request is None:
        name = "this session's pull request"
    elif isinstance(pull_request, str) and pull_request.strip():
        name = _pull_request_name(pull_request)
    else:
        raise ValueError(f"{detail.tool_name} names no pull request")
    if arguments.get("enabled", True) is False:
        verb, settled = "Turning off", "Turned off"
    else:
        verb, settled = "Turning on", "Turned on"
    message = f"{switch} for {name}"
    display = EffectCallDisplay(
        summary=f"{verb} {message}",
        verb=verb,
        message=message,
        settled_verb=settled,
        settled_message=message,
        status_text=f"Waiting for approval to change {switch} for {name}",
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        return state.model_copy(
            update={
                "display": state.display.model_copy(
                    update={"verb": settled, "message": message}
                )
            }
        )

    return _ProjectedCall(
        detail=detail.model_copy(update={"display": display}),
        project_result=project_result,
    )


def _project_pull_request_list(
    detail: GenericEffectDetail, *, verb: str, settled: str, place: str
) -> _ProjectedCall:
    arguments = detail.input if isinstance(detail.input, dict) else {}
    pull_request = arguments.get("pull_request")
    if not isinstance(pull_request, str) or not pull_request.strip():
        raise ValueError(f"{detail.tool_name} names no pull request")
    message = f"{_pull_request_name(pull_request)} {place} this session's pull requests"
    display = EffectCallDisplay(
        summary=f"{verb} {message}",
        verb=verb,
        message=message,
        settled_verb=settled,
        settled_message=message,
        status_text=f"Waiting for approval: {verb.lower()} {message}",
    )

    def project_result(state: CompletedEffectState) -> CompletedEffectState:
        return state.model_copy(
            update={
                "display": state.display.model_copy(
                    update={"verb": settled, "message": message}
                )
            }
        )

    return _ProjectedCall(
        detail=detail.model_copy(update={"display": display}),
        project_result=project_result,
    )


_PATH_PROJECTORS: dict[
    str, Callable[[GenericEffectDetail, Sequence[Path]], _ProjectedCall]
] = {
    "read_file": _project_read,
    "file_system.read_file": _project_read,
    "write_file": _project_write,
    "file_system.write_file": _project_write,
    "edit": _project_edit,
    "file_system.edit": _project_edit,
    "grep": _project_grep,
    "bash": _project_shell,
    "file_system.bash": _project_shell,
}

_CALL_PROJECTORS: dict[str, Callable[[GenericEffectDetail], _ProjectedCall]] = {
    "skill.read": _project_skill,
    "self.sleep": _project_sleep,
    "process.start": _project_process_start,
    "process.stop": _project_process_stop,
    "process.output": _project_process_output,
    "process.list": _project_process_list,
    "process.write": _project_process_write,
    "ui.ask_user_question": _project_ask_user_question,
    "connector_web_search.web_search": _project_connector_web_search,
    "connector_web_search.open_url": _project_connector_open_url,
    "web_search": _project_web_search,
    "vibe.web_search": _project_web_search,
    "web_fetch": _project_web_fetch,
    "vibe.web_fetch": _project_web_fetch,
    "todo": _project_todo,
    "vibe.todo": _project_todo,
    "vibe.cron": _project_cron,
    "vibe.unified_harness_scratchpad": _project_scratchpad,
    "vibe.get_goal": _project_goal,
    "vibe.create_goal": _project_goal,
    "vibe.update_goal": _project_goal,
    "vibe.set_pr_auto_fix": partial(_project_pull_request_switch, switch="auto-fix"),
    "vibe.set_pr_archive_on_merge": partial(
        _project_pull_request_switch, switch="archive after merge"
    ),
    "vibe.set_pr_auto_merge": partial(
        _project_pull_request_switch, switch="auto-merge"
    ),
    "vibe.attach_pull_request": partial(
        _project_pull_request_list, verb="Adding", settled="Added", place="to"
    ),
    "vibe.detach_pull_request": partial(
        _project_pull_request_list, verb="Removing", settled="Removed", place="from"
    ),
}

_TOOL_CATEGORIES: dict[str, UnifiedToolCategory] = {
    "read_file": "file_read",
    "file_system.read_file": "file_read",
    "write_file": "file_write",
    "file_system.write_file": "file_write",
    "edit": "file_edit",
    "file_system.edit": "file_edit",
    "bash": "shell",
    "file_system.bash": "shell",
    "skill.read": "skill",
    "connector_web_search.web_search": "web_search",
    "connector_web_search.open_url": "web_fetch",
    "web_search": "web_search",
    "vibe.web_search": "web_search",
    "web_fetch": "web_fetch",
    "vibe.web_fetch": "web_fetch",
    "grep": "file_search",
    "todo": "todo",
    "vibe.todo": "todo",
    "vibe.cron": "cron",
    "vibe.unified_harness_scratchpad": "scratchpad",
}


__all__ = [
    "TARGET_FILE_CHANGE_ANNOTATION_KEYS",
    "UnifiedToolCategory",
    "is_large_output_receipt",
    "project_unified_history_entry",
    "shell_approval_display",
    "unified_tool_category",
]
