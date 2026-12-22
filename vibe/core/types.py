from __future__ import annotations

from abc import ABC
from enum import StrEnum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import uuid4

if TYPE_CHECKING:
    from vibe.core.tools.base import BaseTool
else:
    BaseTool = Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    model_validator,
)

from vibe.core.experiments.models import EvalResponse
from vibe.core.session.artifacts import SessionArtifact, WorktreeArtifact
from vibe.core.skills.models import ManifestEntry
from vibe.observability.logging import logger
from vibe.user_content import UserDisplayContent, UserResource
from vibe.utils.tool_presentation import ToolCallPresentation, ToolResultPresentation


# Nested ``meta.json`` models keep what a newer build adds, so the file stays
# readable both ways (ADR 0006).
class ScheduledLoop(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    interval_seconds: int
    prompt: str
    next_fire_at: float
    created_at: float


class Backend(StrEnum):
    MISTRAL = auto()
    GENERIC = auto()


class ChildSessionLink(BaseModel):
    model_config = ConfigDict(extra="allow")

    session_id: str
    tool_call_id: str
    agent: str
    relative_path: str | None = None


# Session state rather than a message, because the worktree is created before
# the session has a first turn: there is no message it could belong to, and the
# transcript is rebuilt on every resume from what was persisted here.
class WorktreeContext(BaseModel):
    model_config = ConfigDict(extra="allow")

    entry_id: str
    name: str
    branch: str
    path: str
    created_at: int


# A "cloud" id names a cloud project the starter did not resolve to a local one (the
# flag was off, say): readers must still resolve it through a local project's backing.
# "none" (no id) stamps a projectless session, which runs in a scratch folder.
class SessionProject(BaseModel):
    # A field a newer version adds must not invalidate the whole meta.json.
    model_config = ConfigDict(extra="ignore")

    kind: Literal["local", "cloud", "none"]
    id: str | None = None


type ReplyOutcome = Literal["completed", "failed", "interrupted"]


class OwedReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    to_session_id: str
    turn_id: str
    hops: int = 1
    # Saved as soon as the turn ends, so a send retried later, or after a
    # restart, still reports that turn and not what the session did since.
    text: str | None = None
    # Set by `request_answer`: the reply asks this and waits for an answer.
    question: str | None = None
    outcome: ReplyOutcome | None = None
    # The target heard a wait of the turn: a reopen, or a message joining the
    # turn, does not tell it again.
    told_waiting: bool = False


def _readable_skill_pins(raw: Any) -> Any:
    """An unreadable pick is dropped, so it never makes the session unreadable."""
    if not isinstance(raw, list):
        return raw
    pins: list[ManifestEntry] = []
    for item in raw:
        try:
            pins.append(ManifestEntry.model_validate(item))
        except ValidationError:
            logger.warning("Dropping an unreadable session skill pick: %r", item)
    return pins


class UsageSnapshot(BaseModel):
    """The last measured usage saved by the app server, compatible both ways."""

    model_config = ConfigDict(extra="allow")

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)


class RunningTurnAgent(BaseModel):
    """Agent applied to an unfinished turn when a mid-turn agent switch is pending."""

    turn_id: str = Field(min_length=1)
    agent: str = Field(min_length=1)


class SessionMetadata(BaseModel):
    """The app server's ``meta.json``, written by ``_session_data_store``.

    Compatible both ways (ADR 0006): the store writes only the top-level fields
    a caller changed, so what a newer build wrote survives, and every field has
    a value for "absent".
    A fork writes a new file; ``title_source``, ``project``, ``skill_pins`` and
    the scheduled loops carry over, everything else starts afresh.
    """

    model_config = ConfigDict(extra="allow")

    session_id: str
    parent_session_id: str | None = None
    start_time: str
    end_time: str | None
    git_commit: str | None
    git_branch: str | None
    environment: dict[str, str | None]
    # Where the session began. ``environment.working_directory`` follows it as
    # it moves, so between them the record names both the directory the user
    # started in and the one the session is working in. Neither on its own can
    # do that, which is the whole reason this field exists.
    origin_directory: str | None = None
    username: str
    child_sessions: list[ChildSessionLink] = Field(default_factory=list)
    loops: list[ScheduledLoop] = Field(default_factory=list)
    title: str | None = None
    # Whether the user renamed the Session. Only a user rename writes
    # "manual"; an automatic title never touches it. A file written before the
    # app server owned it has no key: the next open of a local runtime session
    # takes the runtime's value once (``"title_source" not in model_fields_set``).
    title_source: Literal["auto", "manual"] = "auto"
    bumped_at: str | None = None
    # When the user pinned this session, or ``None`` while it is unpinned. A
    # timestamp rather than a flag so the pinned shelf can be ordered by when
    # each pin was made without a second field to keep in step.
    pinned_at: str | None = None
    # When the user archived this session, or ``None`` while it is visible.
    archived_at: str | None = None
    # These fields are absent from sessions written before unseen tracking.
    # Null/null is the lazy migration: old sessions remain seen.
    unseen_at: str | None = None
    seen_at: str | None = None
    # The sticky GrowthBook variant assignment, persisted so a resumed session
    # keeps its buckets. NOTE: plan/org attributes and user_plan are user-scoped,
    # not session-scoped, so they are deliberately NOT persisted here — they are
    # re-resolved from the user-scoped whoami/identity cache on every session, so
    # resuming never reports a stale plan.
    experiments: EvalResponse | None = None
    # Session-scoped config snapshot. New sessions record ``active_model``
    # (the resolved alias) and ``model_name`` (the provider model name) before
    # their first user turn; older snapshots remain valid.
    config: dict[str, JsonValue] | None = None
    # How the app server last drove this session's local runtime: through the
    # Session API or by calling the runtime directly. Fixed when the session
    # opens, so a resume after the switch changed records the new path. ``None``
    # for sessions written before this field existed.
    runtime_path: Literal["session_api", "direct"] | None = None
    # Last saved measurements, not crash-current usage. Older or unmeasured
    # sessions omit them; a fork takes its own runtime's measurements.
    token_usage: UsageSnapshot | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    context_usage: UsageSnapshot | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The context size the gauge last showed on the Session API path. Where the
    # Session API reports none (see ``_harness_usage``), the runtime's own state
    # keeps its reading; a reopened session starts from this one to keep it too.
    # Saved with the rest of this file on every save, close included, so after
    # a crash it can miss the replies since the last save. ``None`` when the app
    # server has shown none, on the direct path, and for older sessions.
    context_tokens: int | None = None
    # The history position of the newest entry ``context_tokens`` accounts
    # for: a reopened session resets the size to 0 for a compaction after it,
    # such as one the app server did not follow. ``None`` when it accounts for
    # no entry: a reopen then resets the size for any compaction it reads.
    context_tokens_position: int | None = None
    # The session's runtime, fixed at creation; ``None`` (older sessions) is local.
    runtime: Literal["local", "target"] | None = None
    # The preview of the session's first user message, already cut for display,
    # which a target Session shows as its preview (its runtime's own is the last
    # reply). ``None`` until the app server has seen that message, and for older
    # sessions.
    first_prompt_preview: str | None = None
    import_provenance: dict[str, JsonValue] | None = None
    created_worktree: WorktreeContext | None = None
    # The project the session was started in, written once; None for unstamped sessions.
    project: SessionProject | None = None
    # Durable external work products (PRs/MRs) observed during this session.
    # Absent from sessions written before this field existed; defaults to [].
    artifacts: list[SessionArtifact] = Field(default_factory=list)
    # PRs/MRs the user dismissed from the session: never recorded again. A
    # fork, a rewind and a /clear replacement carry them over.
    dismissed_artifacts: list[SessionArtifact] = Field(default_factory=list)
    worktrees: list[WorktreeArtifact] = Field(default_factory=list)
    owed_replies: list[OwedReply] = Field(default_factory=list)
    # Failed or interrupted turns that turn/retry re-ran, so clients drop their
    # error once the retry answers, also after the session is reopened.
    retried_turn_ids: list[str] = Field(default_factory=list)
    # The session its question went to, until that session writes back or
    # the user writes; archiving that session afterwards does not clear it.
    awaiting_answer_from: str | None = None
    # The session whose `start_session` started this one, attached or detached.
    spawned_by_session_id: str | None = None
    # The session whose attached `start_session` started this one, which
    # clients nest it under. The local runtime also keeps it in its own store;
    # the target runtime keeps it only here.
    started_by_session_id: str | None = None
    # The ids this session had before `/clear` gave it new ones, oldest first.
    earlier_session_ids: list[str] = Field(default_factory=list)
    # The session a `/clear` of this one started: another session's tools
    # naming this one reach that one.
    cleared_into: str | None = None
    # By the client's id, the sessions its `start_session` started, oldest first.
    started_session_ids: list[str] = Field(default_factory=list)
    # Notes for the model a change made while no process held the session,
    # such as a move to another directory; its next turn sends and clears them.
    pending_context_notes: list[str] = Field(default_factory=list)
    # Agent applied to an unfinished turn while a mid-turn agent switch is
    # pending, so live resume and cold recovery keep its hook scope and defer
    # instruction replacement until the turn ends. ``None`` when no mid-turn
    # switch is pending (absent in older builds); a fork starts idle so it
    # never carries over.
    running_turn_agent: RunningTurnAgent | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The git repository and the checkout (main or linked worktree) the
    # session's folder belongs to, recorded when the folder is set so a session
    # still groups and reads by them once the folder is gone.
    repository_root: str | None = None
    checkout_root: str | None = None
    # Registry skills picked for this session only (``skills/import`` with scope
    # ``session``); reopening the session restores them.
    skill_pins: Annotated[
        list[ManifestEntry], BeforeValidator(_readable_skill_pins)
    ] = Field(default_factory=list)


class FunctionCall(BaseModel):
    name: str | None = None
    arguments: str | None = None


class ToolCall(BaseModel):
    id: str | None = None
    index: int | None = None
    function: FunctionCall = Field(default_factory=FunctionCall)
    type: Literal["function"] = "function"
    presentation: ToolCallPresentation | None = None


def _content_before(v: Any) -> str:
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        parts: list[str] = []
        for p in v:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                parts.append(p["text"])
            else:
                parts.append(str(p))
        return "\n".join(parts)
    return str(v)


Content = Annotated[str, BeforeValidator(_content_before)]


class Role(StrEnum):
    system = auto()
    user = auto()
    assistant = auto()
    tool = auto()


class FileImageSource(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["file"] = "file"
    path: Path


class InlineImageSource(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["inline"] = "inline"
    # Raw base64-encoded bytes (no `data:` prefix). Used when the image has no
    # durable file on disk (session logging disabled): memory-only, never
    # persisted to a session transcript.
    data: str


class ImageAttachment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source: Annotated[FileImageSource | InlineImageSource, Field(discriminator="kind")]
    alias: str
    mime_type: str

    @model_validator(mode="before")
    @classmethod
    def _migrate_flat_source(cls, value: Any) -> Any:
        # Accept and migrate the legacy flat shape `{path|data, ...}` from older
        # session transcripts.
        if not isinstance(value, dict) or "source" in value:
            return value
        if value.get("path") is not None:
            return {**value, "source": {"kind": "file", "path": value["path"]}}
        if value.get("data") is not None:
            return {**value, "source": {"kind": "inline", "data": value["data"]}}
        return value


class PersistedToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output: dict[str, JsonValue]
    duration: float | None = Field(default=None, ge=0)
    cancelled: bool = False
    presentation: ToolResultPresentation | None = None


class ManualShellContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    command: str
    cwd: str
    stdout: str = ""
    stderr: str = ""
    output_text: str = ""
    exit_code: int
    timed_out: bool = False
    interrupted: bool = False
    duration_ms: float = Field(default=0.0, ge=0)
    created_at: int


class LLMMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: Role
    content: Content | None = None
    images: list[ImageAttachment] | None = None
    injected: bool = False
    reasoning_content: Content | None = None
    reasoning_payloads: list[dict[str, Any]] | None = None
    reasoning_message_id: str | None = None
    tool_calls: list[ToolCall] | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_result: PersistedToolResult | None = None
    message_id: str | None = None
    user_display_content: UserDisplayContent | None = None
    input_text: str | None = None
    resources: list[UserResource] | None = None
    manual_shell: ManualShellContext | None = None
    context_boundary: Literal["compaction"] | None = None

    @model_validator(mode="before")
    @classmethod
    def _from_any(cls, v: Any) -> dict[str, Any] | Any:
        if isinstance(v, dict):
            v.setdefault("content", "")
            v.setdefault("role", "assistant")
            if v.get("message_id") is None and v.get("role") != "tool":
                v["message_id"] = str(uuid4())
            if v.get("reasoning_message_id") is None and v.get("reasoning_content"):
                v["reasoning_message_id"] = str(uuid4())
            return v
        role = str(getattr(v, "role", "assistant"))
        reasoning_content = getattr(v, "reasoning_content", None)
        return {
            "role": role,
            "content": getattr(v, "content", ""),
            "reasoning_content": reasoning_content,
            "reasoning_payloads": getattr(v, "reasoning_payloads", None),
            "reasoning_message_id": getattr(v, "reasoning_message_id", None)
            or (str(uuid4()) if reasoning_content else None),
            "tool_calls": getattr(v, "tool_calls", None),
            "name": getattr(v, "name", None),
            "tool_call_id": getattr(v, "tool_call_id", None),
            "tool_result": getattr(v, "tool_result", None),
            "images": getattr(v, "images", None),
            "message_id": getattr(v, "message_id", None)
            or (str(uuid4()) if role != "tool" else None),
            "user_display_content": getattr(v, "user_display_content", None),
            "input_text": getattr(v, "input_text", None),
            "resources": getattr(v, "resources", None),
            "manual_shell": getattr(v, "manual_shell", None),
            "context_boundary": getattr(v, "context_boundary", None),
        }


class BaseEvent(BaseModel, ABC):
    model_config = ConfigDict(arbitrary_types_allowed=True)


class UserMessageEvent(BaseEvent):
    content: str
    message_id: str
    images: list[ImageAttachment] = Field(default_factory=list)
    user_display_content: UserDisplayContent | None = None
    resources: list[UserResource] = Field(default_factory=list)


class AssistantEvent(BaseEvent):
    content: str
    stopped_by_middleware: bool = False
    message_id: str | None = None

    def __add__(self, other: AssistantEvent) -> AssistantEvent:
        return AssistantEvent(
            content=self.content + other.content,
            stopped_by_middleware=self.stopped_by_middleware
            or other.stopped_by_middleware,
            message_id=self.message_id or other.message_id,
        )


class ReasoningEvent(BaseEvent):
    content: str
    message_id: str | None = None


class ToolCallEvent(BaseEvent):
    tool_call_id: str
    tool_name: str
    tool_class: type[BaseTool]
    tool_call_index: int | None = None
    args: BaseModel | None = None
    presentation: ToolCallPresentation | None = None


class ToolResultEvent(BaseEvent):
    tool_name: str
    tool_class: type[BaseTool] | None
    result: BaseModel | None = None
    error: str | None = None
    error_display: str | None = None
    skipped: bool = False
    skip_reason: str | None = None
    cancelled: bool = False
    duration: float | None = None
    tool_call_id: str
    presentation: ToolResultPresentation | None = None
    decision: Literal["execute", "skip"] | None = None
    approval_type: Literal["always", "never", "ask"] | None = None
    approval_source: Literal["config", "smart", "user", "bypass", "never"] | None = None


class ToolStreamEvent(BaseEvent):
    tool_name: str
    message: str
    tool_call_id: str


class WaitingForInputEvent(BaseEvent):
    task_id: str
    label: str | None = None
    predefined_answers: list[str] | None = None


class CompactStartEvent(BaseEvent):
    current_context_tokens: int
    threshold: int
    # WORKAROUND: Using tool_call to communicate compact events to the client.
    # This should be revisited when the ACP protocol defines how compact events
    # should be represented.
    # [RFD](https://agentclientprotocol.com/rfds/session-usage)
    tool_call_id: str


class CompactEndEvent(BaseEvent):
    summary_length: int
    old_session_id: str | None = None
    new_session_id: str | None = None
    # WORKAROUND: Using tool_call to communicate compact events to the client.
    # This should be revisited when the ACP protocol defines how compact events
    # should be represented.
    # [RFD](https://agentclientprotocol.com/rfds/session-usage)
    tool_call_id: str


class AgentProfileChangedEvent(BaseEvent):
    """Emitted when the active agent profile changes during a turn."""

    agent_name: str


class SessionTitleUpdatedEvent(BaseEvent):
    title: str
    session_id: str
