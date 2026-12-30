"""Python models used by the local Harness Session Protocol adapter.

The Session Protocol is distinct from the Core-facing Step Protocol in
``protocol.py``. History entries remain raw JSON objects because the local
Runtime only needs to preserve and project their wire representation.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Sequence
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

type JsonObject = dict[str, JsonValue]
type SessionId = str
type TurnId = str
type EntryId = str
type EventId = int
type QueueItemId = str
type UnixTimeMilliseconds = int
type PublicCallbackId = str
type PublicCallbackKind = Literal["approval", "user_input"]
type PublicRetryCategory = Literal[
    "rate_limited", "server_error", "timed_out", "connection", "unknown"
]
# Public projection of ``vibe._storage.ManagedProcessV1.status``. The protocol
# layer deliberately stays independent from its persistence implementation.
type BackgroundProcessStatus = Literal[
    "running", "completed", "failed", "stopped", "orphaned"
]
type TitleSource = Literal["auto", "manual"]
type HarnessHookPoint = Literal[
    "pre_agent_turn",
    "post_agent_turn",
    "pre_llm_call",
    "post_llm_call",
    "pre_tool_call",
    "post_tool_call",
]

PROTOCOL_VERSION = 1

PUBLIC_SESSION_STATE_FORMAT = "harness.public-session-state/v1"


class SessionProtocolModel(BaseModel):
    """Base model for the camelCase Session Protocol wire format.

    The Step Protocol models in `protocol.py` are snake_case on the wire and
    alias individual fields; the Session Protocol is camelCase throughout, so
    the alias is generated instead.
    """

    model_config = ConfigDict(
        extra="forbid",
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,
    )


class UserDisplayContentAnnotation(SessionProtocolModel):
    version: str = Field(min_length=1)
    host: str = Field(min_length=1)
    content: list[dict[str, JsonValue]]

    @field_validator("version", "host")
    @classmethod
    def strip_nonempty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped


class MessageAnnotations(SessionProtocolModel):
    vibe_user_display_content: UserDisplayContentAnnotation | None = Field(
        default=None,
        alias="vibe.userDisplayContent",
        exclude_if=lambda value: value is None,
    )


class TextContentBlock(SessionProtocolModel):
    type: Literal["text"] = "text"
    text: str = ""


class ImageContentBlock(SessionProtocolModel):
    type: Literal["image"] = "image"
    uri: str
    media_type: str | None = None
    alt_text: str | None = None


class ResourceLinkContentBlock(SessionProtocolModel):
    type: Literal["resource_link"] = "resource_link"
    uri: str
    name: str | None = None
    title: str | None = None
    description: str | None = None
    media_type: str | None = None
    size: int | None = Field(default=None, ge=0)


class EmbeddedResourceContentBlock(SessionProtocolModel):
    type: Literal["embedded_resource"] = "embedded_resource"
    uri: str
    media_type: str | None = None
    text: str | None = None
    blob: str | None = None

    @model_validator(mode="after")
    def validate_content(self) -> Self:
        if (self.text is None) == (self.blob is None):
            raise ValueError("Embedded resources require exactly one of text or blob")
        return self


ContentBlock = Annotated[
    TextContentBlock
    | ImageContentBlock
    | ResourceLinkContentBlock
    | EmbeddedResourceContentBlock,
    Field(discriminator="type"),
]


class TurnContextInputEntry(SessionProtocolModel):
    role: Literal["context"] = "context"
    entry_id: EntryId | None = None
    content: list[ContentBlock] = Field(min_length=1)
    annotations: MessageAnnotations = Field(default_factory=MessageAnnotations)


class TurnUserInputEntry(SessionProtocolModel):
    role: Literal["user"] = "user"
    entry_id: EntryId | None = None
    content: list[ContentBlock] = Field(min_length=1)
    annotations: MessageAnnotations = Field(default_factory=MessageAnnotations)


TurnInputEntry = Annotated[
    TurnContextInputEntry | TurnUserInputEntry, Field(discriminator="role")
]


def _validate_turn_input_entries(entries: list[TurnInputEntry]) -> None:
    user_positions = [
        index for index, entry in enumerate(entries) if entry.role == "user"
    ]
    if len(user_positions) > 1:
        raise ValueError("Turn input accepts at most one user entry")
    if user_positions and user_positions[0] != len(entries) - 1:
        raise ValueError("The user entry must be the final turn input entry")


class QueuedTurn(SessionProtocolModel):
    id: QueueItemId
    created_at: UnixTimeMilliseconds
    entries: list[TurnInputEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_entries(self) -> Self:
        _validate_turn_input_entries(self.entries)
        return self


TURN_QUEUE_MAX_ITEMS = 32


class TurnQueueEditState(SessionProtocolModel):
    queue_item_id: QueueItemId


class TurnQueue(SessionProtocolModel):
    items: list[QueuedTurn]
    paused: bool
    max_items: Annotated[int, Field(ge=1)]
    editing: TurnQueueEditState | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ResolvedPluginDefinition(SessionProtocolModel):
    name: str
    namespace: str
    version: str | None = None
    source_format: str
    manifest_digest: str
    content_digest: str


type PluginComponentKind = Literal[
    "skill",
    "knowledge",
    "library",
    "mcp_server",
    "connector",
    "hook",
    "agent",
    "subagent",
    "tool",
    "unknown",
]


class PluginComponent(SessionProtocolModel):
    kind: PluginComponentKind
    name: str
    source_path: str | None = None
    config: dict[str, JsonValue] = Field(default_factory=dict)


class PluginInfo(SessionProtocolModel):
    workdir: str | None = None
    components: list[PluginComponent] = Field(default_factory=list)
    raw: dict[str, JsonValue] = Field(default_factory=dict)


class TurnQueueUpdatedEvent(SessionProtocolModel):
    type: Literal["turn_queue_updated"] = "turn_queue_updated"
    queue: TurnQueue


class Event(SessionProtocolModel):
    event_id: str
    emitted_at: UnixTimeMilliseconds
    session_id: SessionId
    root_session_id: SessionId | None = None
    payload: TurnQueueUpdatedEvent


type Procedure = Literal[
    "app_server/session/start",
    "app_server/session/fork",
    "app_server/session/history/clear",
    "app_server/session/read",
    "app_server/session/history/list",
    "app_server/session/turns/list",
    "app_server/session/turn/start",
    "app_server/session/turn/enqueue",
    "app_server/session/turn/queue/read",
    "app_server/session/turn/queue/remove",
    "app_server/session/turn/queue/replace",
    "app_server/session/turn/queue/edit/start",
    "app_server/session/turn/queue/edit/save",
    "app_server/session/turn/queue/edit/cancel",
    "app_server/session/turn/queue/edit/abandon",
    "app_server/session/turn/queue/steer",
    "app_server/session/turn/queue/resume",
    "app_server/session/turn/steer",
    "app_server/session/turn/interrupt",
    "app_server/session/config/read",
    "app_server/session/config/write",
    "app_server/session/plugin/info",
    "app_server/session/plugin/reload",
    "app_server/session/callback/result",
    "app_server/session/events/read",
    "app_server/session/shellCommand",
    "app_server/session/shellCommand/interrupt",
]

APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES: tuple[Procedure, ...] = (
    "app_server/session/start",
    "app_server/session/fork",
    "app_server/session/history/clear",
    "app_server/session/read",
    "app_server/session/history/list",
    "app_server/session/turns/list",
    "app_server/session/turn/start",
    "app_server/session/turn/enqueue",
    "app_server/session/turn/queue/read",
    "app_server/session/turn/queue/remove",
    "app_server/session/turn/queue/replace",
    "app_server/session/turn/queue/edit/start",
    "app_server/session/turn/queue/edit/save",
    "app_server/session/turn/queue/edit/cancel",
    "app_server/session/turn/queue/edit/abandon",
    "app_server/session/turn/queue/steer",
    "app_server/session/turn/queue/resume",
    "app_server/session/turn/steer",
    "app_server/session/turn/interrupt",
    "app_server/session/config/read",
    "app_server/session/config/write",
    "app_server/session/callback/result",
    "app_server/session/events/read",
    "app_server/session/shellCommand",
    "app_server/session/shellCommand/interrupt",
)

APP_SERVER_SESSION_PLUGIN_PROCEDURES: tuple[Procedure, ...] = (
    "app_server/session/plugin/info",
    "app_server/session/plugin/reload",
)


class ProtocolError(SessionProtocolModel):
    """A serializable failure. `retryable` describes executor behavior."""

    code: str
    message: str
    retryable: bool = False
    details: JsonValue = None


class PublicError(SessionProtocolModel):
    """Client-facing error details."""

    message: str
    code: str | None = None
    details: JsonValue = None
    # Set only on a failed Turn's error: whether the same request may succeed
    # if sent again, as the Runtime decided. Absent means false or not
    # recorded (older errors). Omitted while false, so older readers still
    # read an error that is not retryable.
    retryable: bool = Field(default=False, exclude_if=lambda value: not value)


class TokenUsage(SessionProtocolModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)


class IdleSessionStatus(SessionProtocolModel):
    type: Literal["idle"] = "idle"


class RunningSessionStatus(SessionProtocolModel):
    type: Literal["running"] = "running"
    active_turn_id: TurnId


class BlockedSessionStatus(SessionProtocolModel):
    """Public blocking is reserved for approval and user input.

    Waiting on a private client tool or hook keeps the public session running.
    """

    type: Literal["blocked"] = "blocked"
    active_turn_id: TurnId
    callback_id: PublicCallbackId
    callback_kind: PublicCallbackKind


class FailedSessionStatus(SessionProtocolModel):
    type: Literal["failed"] = "failed"
    message: str


class ArchivedSessionStatus(SessionProtocolModel):
    type: Literal["archived"] = "archived"


PublicSessionStatus = Annotated[
    IdleSessionStatus
    | RunningSessionStatus
    | BlockedSessionStatus
    | FailedSessionStatus
    | ArchivedSessionStatus,
    Field(discriminator="type"),
]


class HistoryCursor(SessionProtocolModel):
    """Neighbours of a history page, or null at the oldest/newest boundary."""

    before: EntryId | None = None
    after: EntryId | None = None


class HostEffectRecord(SessionProtocolModel):
    """One terminal transcript effect entry authored by the Host.

    The Host, not a model tool call, produces the effect (a user-run shell
    command is one example). Presentation stays raw JSON at this boundary --
    `detail` and `state` use the same public-entry shapes clients validate --
    while the Runtime owns durability, id uniqueness, and the session-scoped
    envelope fields. Only terminal records belong here: streaming state lives
    in the live event stream, never in the durable projection.
    """

    id: EntryId
    title: str
    turn_id: TurnId | None = None
    created_at: UnixTimeMilliseconds
    updated_at: UnixTimeMilliseconds
    detail: JsonObject
    state: JsonObject


class PublicHistoryPageBase(SessionProtocolModel):
    """A window of public history, always ordered from oldest to newest.

    `entries` remains raw JSON because this adapter preserves protocol-shaped
    history without owning the complete public history union.
    """

    entries: list[JsonObject] = Field(default_factory=list)
    cursor: HistoryCursor = Field(default_factory=HistoryCursor)

    @field_serializer("entries", mode="wrap")
    def _serialize_entries(
        self, entries: Sequence[JsonObject], handler: SerializerFunctionWrapHandler
    ) -> object:
        # A loaded session may hold its older entries on disk behind a
        # sequence that reads them on demand, without keeping them; a dump
        # needs them all.
        return handler(entries if isinstance(entries, list) else list(entries))


class LatestPublicHistoryPage(PublicHistoryPageBase):
    range: Literal["latest"] = "latest"


class PagedPublicHistoryPage(PublicHistoryPageBase):
    range: Literal["page"] = "page"


PublicHistoryPage = Annotated[
    LatestPublicHistoryPage | PagedPublicHistoryPage, Field(discriminator="range")
]


class InProgressPublicTurn(SessionProtocolModel):
    id: TurnId
    session_id: SessionId
    status: Literal["in_progress"] = "in_progress"
    queue_item_id: str | None = None
    input_entry_id: EntryId | None = None
    started_at: UnixTimeMilliseconds


class CompletedPublicTurn(SessionProtocolModel):
    id: TurnId
    session_id: SessionId
    status: Literal["completed"] = "completed"
    queue_item_id: str | None = None
    input_entry_id: EntryId | None = None
    started_at: UnixTimeMilliseconds
    completed_at: UnixTimeMilliseconds
    # ``limit``: the Turn hit its iteration limit. ``length``: its last answer
    # was cut off at the output-token cap.
    stop_reason: Literal["limit", "length"] | None = None
    # Set only when a ``pre_agent_turn`` hook skipped the Turn, or a
    # ``pre_llm_call`` hook skipped one of its model calls: the text of the
    # hook's reason, which is the Turn's whole output; empty when a
    # ``pre_llm_call`` hook gave none. Omitted when unset so a Turn that was not
    # skipped stays readable by a reader without this field.
    skip_reason: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Set only when a ``post_llm_call`` or ``post_agent_turn`` hook rejected the
    # Turn's answer: the text of the hook's reason, which is the Turn's whole
    # output. Omitted when unset so a Turn that was not rejected stays readable by
    # a reader without this field.
    reject_reason: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Set only when Core stopped the Turn because the same tool call failed
    # repeatedly: the text it ended the Turn with, which is the Turn's whole
    # output. A field of its own, not a ``stop_reason`` value, so a reader that
    # predates it still loads the Turn. Omitted when unset.
    repeated_tool_failure: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class FailedPublicTurn(SessionProtocolModel):
    id: TurnId
    session_id: SessionId
    status: Literal["failed"] = "failed"
    queue_item_id: str | None = None
    input_entry_id: EntryId | None = None
    started_at: UnixTimeMilliseconds
    completed_at: UnixTimeMilliseconds
    error: PublicError


class InterruptedPublicTurn(SessionProtocolModel):
    id: TurnId
    session_id: SessionId
    status: Literal["interrupted"] = "interrupted"
    queue_item_id: str | None = None
    input_entry_id: EntryId | None = None
    started_at: UnixTimeMilliseconds
    completed_at: UnixTimeMilliseconds
    reason: str | None = None


PublicTurn = Annotated[
    InProgressPublicTurn
    | CompletedPublicTurn
    | FailedPublicTurn
    | InterruptedPublicTurn,
    Field(discriminator="status"),
]


class PublicSession(SessionProtocolModel):
    id: SessionId
    root_session_id: SessionId | None = None
    parent_session_id: SessionId | None = None
    title: str | None = None
    # Whether ``title`` was set by a user rename ("manual") or by an automatic
    # title writer ("auto"), as the rename that set it said. Stored so the
    # record survives resumes.
    title_source: TitleSource = "auto"
    preview: str = ""
    status: PublicSessionStatus
    created_at: UnixTimeMilliseconds
    updated_at: UnixTimeMilliseconds
    token_usage: TokenUsage | None = None
    # The latest reply's usage, kept as the context gauge's last reading.
    context_usage: TokenUsage | None = None
    # Set when ``context_usage`` no longer measures the context: after a reply
    # without usage or reporting no input, or a change of model facts, of the
    # compaction model's window or of image delivery. Core then has no
    # measurement, so the Session API reports no context size; the gauge keeps
    # the last reading. Omitted while unset.
    context_unmeasured: bool = Field(default=False, exclude_if=lambda value: not value)


class PublicRetryState(SessionProtocolModel):
    turn_id: TurnId
    category: PublicRetryCategory
    detail: str
    retry_at: UnixTimeMilliseconds
    retry_attempt: int
    call_id: str
    """The model call waiting to be retried: its action ID, unique within the
    Session."""


class PublicBackgroundProcess(SessionProtocolModel):
    process_id: str
    command: str
    description: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    status: BackgroundProcessStatus
    exit_code: int | None = None
    created_at: str


class BackgroundProcessStopResult(SessionProtocolModel):
    process_id: str
    status: BackgroundProcessStatus
    exit_code: int | None = None


class BackgroundProcessOutputRead(SessionProtocolModel):
    process_id: str
    from_end: bool
    cursor: int = Field(ge=0, strict=True)
    wait_ms: int = Field(ge=0, le=5_000, strict=True)
    max_bytes: int = Field(ge=1, le=64_000, strict=True)


class BackgroundProcessOutputAvailable(SessionProtocolModel):
    availability: Literal["available"] = "available"
    process_id: str
    output_base64: str
    output_start_cursor: int = Field(ge=0, strict=True)
    next_cursor: int = Field(ge=0, strict=True)
    bytes_available: int = Field(ge=0, strict=True)
    has_more: bool
    truncated_before: bool
    is_final: bool

    @model_validator(mode="after")
    def validate_cursor_range(self) -> Self:
        if not (self.output_start_cursor <= self.next_cursor <= self.bytes_available):
            raise ValueError("process output cursors are not ordered")
        try:
            output = base64.b64decode(self.output_base64, validate=True)
        except (binascii.Error, ValueError) as error:
            raise ValueError("process output is not valid base64") from error
        if len(output) > self.next_cursor - self.output_start_cursor:
            raise ValueError("process output bytes exceed its cursor range")
        return self


class BackgroundProcessOutputUnavailable(SessionProtocolModel):
    availability: Literal["unavailable"] = "unavailable"
    process_id: str


BackgroundProcessOutputResult = Annotated[
    BackgroundProcessOutputAvailable | BackgroundProcessOutputUnavailable,
    Field(discriminator="availability"),
]


class PublicSessionState(SessionProtocolModel):
    format: Literal["harness.public-session-state/v1"] = (
        "harness.public-session-state/v1"
    )
    session: PublicSession
    history: LatestPublicHistoryPage = Field(default_factory=LatestPublicHistoryPage)
    active_callbacks: list[JsonObject] = Field(default_factory=list)
    latest_turn: PublicTurn | None = None
    turn_queue: TurnQueue
    background_processes: list[PublicBackgroundProcess] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    retrying: PublicRetryState | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SessionSnapshot(SessionProtocolModel):
    """Public state plus the watermark of the last event it includes.

    The watermark is separate from mutable public state and is never a private
    storage offset.
    """

    state: PublicSessionState
    history_limit: int = Field(ge=0)
    watermark: EventId = Field(ge=0)


class ClientSessionExtensions(SessionProtocolModel):
    """Client-provided session capabilities.

    Model routing, credentials, workspace trust, plugins, and product
    configuration are Runtime/Host configuration and never arrive here.

    `client_tool_groups` is raw JSON at this boundary. The Step Protocol's
    `RustToolGroupDefinition` models the same concept but serializes snake_case
    for the Core binding, so it cannot be reused on this camelCase wire.
    """

    client_tool_groups: list[JsonObject] = Field(default_factory=list)
    client_hooks: list[HarnessHookPoint] = Field(default_factory=list)


class SessionStartParams(SessionProtocolModel):
    client_extensions: ClientSessionExtensions = Field(
        default_factory=ClientSessionExtensions
    )
    history_limit: int = Field(ge=0)


class SessionStartResult(SessionProtocolModel):
    snapshot: SessionSnapshot


class SessionReadParams(SessionProtocolModel):
    session_id: SessionId
    history_limit: int = Field(ge=0)


class SessionReadResult(SessionProtocolModel):
    snapshot: SessionSnapshot


class SessionCloseParams(SessionProtocolModel):
    session_id: SessionId


class SessionCloseResult(SessionProtocolModel):
    """`closed` is true when this call archived the session.

    `session/close` is idle-only and idempotently archives the session. It
    never implicitly interrupts a turn or cancels a callback.
    """

    closed: bool


class _TurnQueueInputParams(SessionProtocolModel):
    idempotency_key: str | None = None
    session_id: SessionId
    entries: list[TurnInputEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_entries(self) -> Self:
        _validate_turn_input_entries(self.entries)
        return self


class TurnEnqueueParams(_TurnQueueInputParams):
    pass


class TurnEnqueueResponse(SessionProtocolModel):
    queue_item_id: QueueItemId


class TurnQueueReadParams(SessionProtocolModel):
    session_id: SessionId


class TurnQueueReadResponse(SessionProtocolModel):
    queue: TurnQueue


class TurnQueueRemoveParams(SessionProtocolModel):
    session_id: SessionId
    queue_item_id: QueueItemId


class TurnQueueRemoveResponse(SessionProtocolModel):
    pass


class TurnQueueReplaceParams(_TurnQueueInputParams):
    queue_item_id: QueueItemId


class TurnQueueReplaceResponse(SessionProtocolModel):
    queue_item_id: QueueItemId


class _TurnQueueEditParams(SessionProtocolModel):
    session_id: SessionId
    queue_item_id: QueueItemId
    edit_id: UUID


class TurnQueueEditStartParams(_TurnQueueEditParams):
    pass


class TurnQueueEditStartResponse(SessionProtocolModel):
    queue_item_id: QueueItemId


class TurnQueueEditSaveParams(_TurnQueueEditParams):
    idempotency_key: str
    entries: list[TurnInputEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_entries(self) -> Self:
        _validate_turn_input_entries(self.entries)
        return self


class TurnQueueEditSaveResponse(SessionProtocolModel):
    queue_item_id: QueueItemId


class TurnQueueEditCancelParams(_TurnQueueEditParams):
    pass


class TurnQueueEditCancelResponse(SessionProtocolModel):
    pass


class TurnQueueEditAbandonParams(_TurnQueueEditParams):
    pass


class TurnQueueEditAbandonResponse(SessionProtocolModel):
    pass


class TurnQueueSteerParams(SessionProtocolModel):
    session_id: SessionId
    queue_item_id: QueueItemId
    expected_turn_id: TurnId


class TurnQueueSteerResponse(SessionProtocolModel):
    queue_item_id: QueueItemId
    turn_id: TurnId


class TurnQueueResumeParams(SessionProtocolModel):
    session_id: SessionId


class TurnQueueResumeResponse(SessionProtocolModel):
    pass


__all__ = [
    "APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES",
    "APP_SERVER_SESSION_PLUGIN_PROCEDURES",
    "PROTOCOL_VERSION",
    "PUBLIC_SESSION_STATE_FORMAT",
    "TURN_QUEUE_MAX_ITEMS",
    "ArchivedSessionStatus",
    "BackgroundProcessOutputAvailable",
    "BackgroundProcessOutputRead",
    "BackgroundProcessOutputResult",
    "BackgroundProcessOutputUnavailable",
    "BackgroundProcessStatus",
    "BackgroundProcessStopResult",
    "BlockedSessionStatus",
    "ClientSessionExtensions",
    "CompletedPublicTurn",
    "ContentBlock",
    "EmbeddedResourceContentBlock",
    "EntryId",
    "Event",
    "EventId",
    "FailedPublicTurn",
    "FailedSessionStatus",
    "HarnessHookPoint",
    "HistoryCursor",
    "HostEffectRecord",
    "IdleSessionStatus",
    "ImageContentBlock",
    "InProgressPublicTurn",
    "InterruptedPublicTurn",
    "JsonObject",
    "LatestPublicHistoryPage",
    "MessageAnnotations",
    "PagedPublicHistoryPage",
    "PluginComponent",
    "PluginComponentKind",
    "PluginInfo",
    "Procedure",
    "ProtocolError",
    "PublicBackgroundProcess",
    "PublicCallbackId",
    "PublicCallbackKind",
    "PublicError",
    "PublicHistoryPage",
    "PublicHistoryPageBase",
    "PublicRetryCategory",
    "PublicRetryState",
    "PublicSession",
    "PublicSessionState",
    "PublicSessionStatus",
    "PublicTurn",
    "QueueItemId",
    "QueuedTurn",
    "ResolvedPluginDefinition",
    "ResourceLinkContentBlock",
    "RunningSessionStatus",
    "SessionCloseParams",
    "SessionCloseResult",
    "SessionId",
    "SessionProtocolModel",
    "SessionReadParams",
    "SessionReadResult",
    "SessionSnapshot",
    "SessionStartParams",
    "SessionStartResult",
    "TextContentBlock",
    "TokenUsage",
    "TurnContextInputEntry",
    "TurnEnqueueParams",
    "TurnEnqueueResponse",
    "TurnId",
    "TurnInputEntry",
    "TurnQueue",
    "TurnQueueEditAbandonParams",
    "TurnQueueEditAbandonResponse",
    "TurnQueueEditCancelParams",
    "TurnQueueEditCancelResponse",
    "TurnQueueEditSaveParams",
    "TurnQueueEditSaveResponse",
    "TurnQueueEditStartParams",
    "TurnQueueEditStartResponse",
    "TurnQueueEditState",
    "TurnQueueReadParams",
    "TurnQueueReadResponse",
    "TurnQueueRemoveParams",
    "TurnQueueRemoveResponse",
    "TurnQueueReplaceParams",
    "TurnQueueReplaceResponse",
    "TurnQueueResumeParams",
    "TurnQueueResumeResponse",
    "TurnQueueSteerParams",
    "TurnQueueSteerResponse",
    "TurnQueueUpdatedEvent",
    "TurnUserInputEntry",
    "UnixTimeMilliseconds",
    "UserDisplayContentAnnotation",
]
