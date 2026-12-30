"""Durable callback requests and results for the Session API."""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    JsonValue,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    Tag,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import PydanticCustomError

from ....session_values import (
    EXPERIMENTAL,
    _known_tags,
    _read_raw_variant,
    _variant_tag,
    _write_raw_variant,
)
from .base import JsonSchema, SessionModel, read_unknown_variant, write_unknown_variant
from .common import (
    CallbackId,
    EncryptedValue,
    ProtocolError,
    SessionId,
    ToolCallId,
    ToolKind,
    TurnId,
    UnknownValue,
)
from .configuration import AgentHarnessState, ToolAnnotations
from .content import UNSUPPORTED_CONTENT_ERROR, ContentBlock, refuse_unsupported_blocks

type CallbackKind = Literal[
    "approval",
    "user_input",
    "auth",
    "client_tool",
    "client_hook",
    "execute_code",
    "start_subagent",
]

# Whether an open callback of each kind leaves its session waiting on a client answer. A
# reader treats a kind missing from this table as not blocking, so a new kind is classed
# here before a worker opens it.
CALLBACK_KIND_BLOCKS: Mapping[CallbackKind, bool] = {
    "approval": True,
    "user_input": True,
    "auth": True,
    "client_tool": True,
    "client_hook": False,
    "execute_code": False,
    "start_subagent": False,
}

BLOCKING_CALLBACK_KINDS: frozenset[CallbackKind] = frozenset(
    kind for kind, blocks in CALLBACK_KIND_BLOCKS.items() if blocks
)


class BaseSessionCallback(SessionModel):
    id: CallbackId
    turn_id: TurnId | None = None
    # Owner of the callback, set only on the copy a callback provider hands to its handler.
    # Never serialized: the wire carries the owner next to the callback (``TreeCallback``).
    session_id: SkipJsonSchema[SessionId | None] = Field(default=None, exclude=True)
    """Session that opened the callback. Set on the callback a provider handler receives."""
    parent_session_id: SkipJsonSchema[SessionId | None] = Field(default=None, exclude=True)
    """Parent of the owner Session, None for a root. Set on the callback a provider handler
    receives."""
    agent_path: SkipJsonSchema[str | None] = Field(default=None, exclude=True)
    """Path of the owner in its agent tree, ``/root`` for the root. Set on the callback a provider
    handler receives, except for a child whose transport cannot watch the callback tree (such as a
    control plane without the tree routes): its path is then unknown and stays None."""


class ApprovalCallback(BaseSessionCallback):
    kind: Literal["approval"] = "approval"
    tool_call_id: ToolCallId
    tool_id: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Stable permission tool identity. Absent on legacy Hook approvals.",
    )
    name: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Model-visible tool name. Absent on legacy Hook approvals and on Hook approvals "
            "of builtin tools."
        ),
    )
    tool_kind: ToolKind | UnknownValue | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Where the tool comes from. Absent when the Harness does not know.",
    )
    tool_description: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The tool description the model reads. Absent for built-in tools.",
    )
    input_schema: JsonSchema | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="JSON Schema of the tool input. Absent for built-in tools.",
    )
    output_schema: JsonSchema | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="JSON Schema of the tool output, when the tool declares one.",
    )
    tool_annotations: ToolAnnotations | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The hints the tool declares, such as readOnlyHint. Absent when it declares none; "
            "an absent hint takes the MCP default."
        ),
    )
    tool_definition: dict[str, JsonValue] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The whole tool as its MCP server or connector listed it, by MCP's field names, "
            "such as title, annotations, outputSchema and _meta. Absent for other tools."
        ),
    )
    tool_source: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The MCP server or connector that lists the tool. Absent for other tools.",
    )
    hook: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Name of the pre-tool-call Hook that asked for this approval. "
            "Absent when the agent's permission policy asked."
        ),
    )
    resolved_path: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Canonical absolute target path resolved by an unsandboxed local host for a file "
            "tool approval when outside-default-scope opt-in is supported. Absent when not "
            "applicable or unavailable."
        ),
    )
    outside_default_scope: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Whether resolved_path is outside the local Session's default file scope "
            "(so plain allow would not reach it and allowOutsideDefaultScope: true is required). "
            "Absent when not applicable or unavailable."
        ),
    )
    title: str
    description: str = ""
    input: JsonValue = None


class UserInputCallback(BaseSessionCallback):
    kind: Literal["user_input"] = "user_input"
    message: list[ContentBlock] = Field(default_factory=list)
    response_schema: JsonSchema | None = None

    # For the rolling deploy only: a reader one release older cannot read such a callback, and
    # an Agents SDK of that release fails the whole callbacks list on it. Refused here, as
    # before UnknownContentBlock, the callback stays out of the Session API's callbacks list,
    # and its event reads as unknown.
    # TODO: remove in the release after the Session API server with UnknownContentBlock is in
    # production.
    @field_validator("message")
    @classmethod
    def _refuse_unsupported_blocks(cls, message: list[ContentBlock]) -> list[ContentBlock]:
        try:
            # An older reader reads audio and SVG images, so this guard keeps them.
            return refuse_unsupported_blocks(message, refuse_unsupported_media=False)
        except ValueError as error:
            raise PydanticCustomError(
                UNSUPPORTED_CONTENT_ERROR, "{reason}", {"reason": str(error)}
            ) from error


type AuthSource = Literal["connector", "mcp"]
type AuthMode = Literal["connect", "reconnect"]


class AuthRequest(SessionModel):
    """One source the user is asked to sign in to."""

    source: AuthSource | UnknownValue
    id: str = Field(description="Connector ID, or MCP source name.")
    name: str = Field(description="Display name. The ID when the opener does not know a name.")
    mode: AuthMode | UnknownValue = Field(
        default="connect",
        description="`reconnect` asks the user to sign in again to a source already connected.",
    )


class AuthCallback(BaseSessionCallback):
    """Ask the user to sign in to one or more sources.

    Answer it with an ``AuthResult`` as the callback result's ``output``.
    """

    kind: Literal["auth"] = "auth"
    tool_call_id: ToolCallId = Field(
        description="The model's tool call that asked for the sign-in.",
    )
    requests: Annotated[list[AuthRequest], Field(min_length=1)]
    reason: str = Field(
        default="",
        exclude_if=lambda value: not value,
        description="Why the agent needs the sign-in, when it says.",
    )


class AuthResult(SessionModel):
    """The answer to an ``AuthCallback``: the request IDs the user connected or denied.

    Name each request in one list. A Harness Session refuses an answer that leaves one out,
    and the callback stays open.
    """

    connected: list[str] = Field(default_factory=list)
    denied: list[str] = Field(default_factory=list)
    next_steps: str = Field(
        default="",
        exclude_if=lambda value: not value,
        description="Optional instruction for the model on how to continue.",
    )


class ClientToolCallback(BaseSessionCallback):
    kind: Literal["client_tool"] = "client_tool"
    tool_call_id: ToolCallId = Field(
        description="The tool call this callback executes, whose tool result holds the answer.",
    )
    name: str
    input: JsonValue = None
    injected_session_inputs: Annotated[dict[str, JsonValue], Field(default_factory=dict)] = Field(
        default_factory=dict,
        description=(
            "Session inputs selected for this invocation by the Harness, "
            "kept apart from the model-written input."
        ),
    )


class ClientHookCallback(BaseSessionCallback):
    kind: Literal["client_hook"] = "client_hook"
    name: str
    input: JsonValue = None
    injected_session_inputs: Annotated[dict[str, JsonValue], Field(default_factory=dict)] = Field(
        default_factory=dict,
        description=(
            "Session inputs selected for this invocation by the Harness, "
            "kept apart from the Harness-generated hook data in input."
        ),
    )


class ExecuteCodeCallback(BaseSessionCallback):
    kind: Literal["execute_code"] = "execute_code"
    code: str


class StartSubagentCallback(BaseSessionCallback):
    kind: Literal["start_subagent"] = "start_subagent"
    agent_config: AgentHarnessState


class EncryptedCallback(BaseSessionCallback):
    """A callback of an encrypted Session, with its content sealed.

    The worker writes it instead of the callback. ``encrypted`` holds the whole callback as JSON. A
    few fields stay in plain text so that the control plane can track open callbacks and the Turns
    they block: ``id``, ``turn_id``, the callback's kind as ``callback_kind``, and its
    ``tool_call_id`` and tool ``name`` when it has them. Every other field, the input and the
    injected Session inputs included, is only in ``encrypted``. The plain-text fields repeat the
    sealed ones.

    ``kind`` is ``encrypted``: a client that cannot decrypt the callback reads it as a kind it does
    not know, and does not answer it.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    kind: Literal["encrypted"] = "encrypted"
    callback_kind: CallbackKind | UnknownValue
    tool_call_id: ToolCallId | None = Field(default=None, exclude_if=lambda value: value is None)
    name: str | None = Field(default=None, exclude_if=lambda value: value is None)
    encrypted: EncryptedValue


class UnknownCallback(BaseSessionCallback):
    """A callback of a kind added after your SDK version.

    Such a callback is kept, so that it does not fail the callbacks list or the event that
    holds it. Its kind is saved in ``original_kind`` and its other fields are kept as they
    came. Its own ``kind`` is ``unknown``, so a ``match`` on ``kind`` still works for the
    known ones. Leave it open for a client that knows its kind, or refuse it so that the
    turn goes on. Serialized, it has its own ``kind`` and no ``original_kind``; its own
    fields are as they came, the fields every callback shares as this reader models them. A
    writer never sends one.
    """

    model_config = ConfigDict(extra="allow")

    kind: Literal["unknown"] = "unknown"
    original_kind: str

    @model_validator(mode="before")
    @classmethod
    def wrap_wire_callback(cls, value: object) -> object:
        return read_unknown_variant(value, _CALLBACK_KINDS, "kind")

    @model_serializer(mode="wrap")
    def write_wire_callback(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ) -> dict[str, Any]:
        return write_unknown_variant(
            handler(self), self.original_kind, self.model_extra, info, "kind"
        )


def _callback_variant(value: object) -> str | None:
    return _variant_tag(value, "kind", _CALLBACK_KINDS)


# TODO: an older client reads a new callback kind but cannot answer it, so its turn waits. Gate
# each new kind behind a flag the client sets at session creation, so an older client never gets
# a kind it cannot handle.
type SessionCallback = Annotated[
    Annotated[ApprovalCallback, Tag("approval")]
    | Annotated[UserInputCallback, Tag("user_input")]
    | Annotated[AuthCallback, Tag("auth")]
    | Annotated[ClientToolCallback, Tag("client_tool")]
    | Annotated[ClientHookCallback, Tag("client_hook")]
    | Annotated[ExecuteCodeCallback, Tag("execute_code")]
    | Annotated[StartSubagentCallback, Tag("start_subagent")]
    | Annotated[EncryptedCallback, Tag("encrypted")]
    | Annotated[UnknownCallback, Tag("unknown")],
    Discriminator(_callback_variant),
]

_CALLBACK_KINDS = _known_tags(SessionCallback)

SessionCallbackAdapter: TypeAdapter[SessionCallback] = TypeAdapter(SessionCallback)


def callback_wire_kind(callback: SessionCallback) -> str:
    """The callback's kind as the wire names it, also for a kind this reader does not know."""
    return callback.original_kind if isinstance(callback, UnknownCallback) else callback.kind


def callback_kind(callback: SessionCallback) -> str:
    """The kind of the callback, sealed or not: an encrypted callback names the kind it seals in
    plain text, and a callback of a kind this reader does not know keeps its own."""
    if isinstance(callback, EncryptedCallback):
        return str(callback.callback_kind)
    return callback_wire_kind(callback)


def callback_blocks(callback: SessionCallback) -> bool:
    """Whether the open callback leaves its session waiting on a client answer, whether or not
    this reader can open or answer it."""
    return callback_kind(callback) in BLOCKING_CALLBACK_KINDS


class TreeCallback(SessionModel):
    """One open callback of a Session tree, with the Session that opened it."""

    session_id: SessionId
    parent_session_id: SessionId | None = None
    agent_path: str
    callback: SessionCallback


class CallbackResult(SessionModel):
    """Answer a durable callback by its stable identity."""

    callback_id: CallbackId
    output: JsonValue = None
    annotations: dict[str, JsonValue] = Field(default_factory=dict)
    error: ProtocolError | None = None
    content: list[ContentBlock] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Client tool answers only: the content blocks the model sees. Without it the "
            "model sees `output` as text."
        ),
    )
    is_error: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "Client tool answers only: a tool execution error (MCP `isError`). The model sees "
            "the content and can retry; `error` instead reports that the call did not run."
        ),
    )
    meta: dict[str, JsonValue] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Client tool answers only: host metadata, MCP `_meta`. Never shown to the model."
        ),
    )

    @field_validator("content")
    @classmethod
    def _refuse_unsupported_blocks(
        cls, content: list[ContentBlock] | None
    ) -> list[ContentBlock] | None:
        if content is None:
            return None
        # Audio fails the call when the answer reaches the Turn, as it did before, so an
        # accepted answer in a Workflow history still reads on replay.
        return refuse_unsupported_blocks(content, refuse_unsupported_media=False)


class EncryptedCallbackResult(SessionModel):
    """The answer to a callback of an encrypted Session, with its content sealed.

    The client sends it instead of a ``CallbackResult``. ``encrypted`` holds the whole
    ``CallbackResult`` as JSON. ``callback_id`` stays in plain text and repeats the sealed one.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    callback_id: CallbackId
    encrypted: EncryptedValue


type ApprovalScope = Literal["once", "session"]


# Reject unknown fields so a misspelled scope cannot silently become "once".
class _ApprovalAnswerModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AllowApproval(_ApprovalAnswerModel):
    """Allow this call once, or matching calls for the rest of the session.

    A matching call uses the same tool with the same arguments.
    """

    decision: Literal["allow"] = "allow"
    """Always ``"allow"``."""
    scope: ApprovalScope = "once"
    """``"once"`` for this call. ``"session"`` also allows the same call with the same input for
    the rest of the session.
    """
    allow_outside_default_scope: bool = Field(
        default=False,
        validation_alias=AliasChoices("allowOutsideDefaultScope", "allow_outside_default_scope"),
        serialization_alias="allowOutsideDefaultScope",
        exclude_if=lambda value: not value,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Allow this single local file tool call to reach a path outside the default "
            'workspace and temporary roots. Valid only with scope "once" on a local host '
            "file call whose approval request carries a matching resolved_path; legacy "
            "requests without one can still be answered normally. Omitted on the wire when "
            "false."
        ),
    )

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo):  # noqa: ANN202 -- a return annotation replaces the model's JSON schema with an empty object.
        dumped = handler(self)
        if (
            isinstance(dumped, dict)
            and info.by_alias is not False
            and "allow_outside_default_scope" in dumped
        ):
            dumped["allowOutsideDefaultScope"] = dumped.pop("allow_outside_default_scope")
        return dumped


BLANK_DENY_REASON_ERROR = "blank_deny_reason"


class DenyApproval(_ApprovalAnswerModel):
    """Deny this call."""

    decision: Literal["deny"] = "deny"
    """Always ``"deny"``."""
    reason: str | None = Field(default=None, exclude_if=lambda value: value is None)
    """Plain text the model reads as the denied call's result and error message. Without it,
    the model reads "Tool call was rejected during approval." For an approval a
    ``pre_tool_call`` hook asked for, it is the reason the hook skips the call. A blank
    reason is refused: leave it out to deny without one. An agent deployed with an older SDK
    refuses an answer that sets it, and the approval stays open.
    """

    @field_validator("reason")
    @classmethod
    def _refuse_a_blank_reason(cls, reason: str | None) -> str | None:
        if reason is not None and not reason.strip():
            raise PydanticCustomError(
                BLANK_DENY_REASON_ERROR,
                "A deny reason must not be blank; leave it out to deny without one.",
            )
        return reason


type ApprovalAnswer = AllowApproval | DenyApproval


# Frozen because producers hold these as shared constants, so one instance reaches many
# published events.
class AnsweredCallbackOutcome(SessionModel):
    model_config = ConfigDict(frozen=True)

    outcome: Literal["answered"] = "answered"
    output: JsonValue = None


class CancelledCallbackOutcome(SessionModel):
    model_config = ConfigDict(frozen=True)

    outcome: Literal["cancelled"] = "cancelled"
    reason: str | None = None


class FailedCallbackOutcome(SessionModel):
    model_config = ConfigDict(frozen=True)

    outcome: Literal["failed"] = "failed"
    error: ProtocolError


class UnknownCallbackOutcome(SessionModel):
    """A callback outcome added after your SDK version.

    Such an outcome is kept, so that it does not fail the event that holds it. Its outcome
    is saved in ``original_outcome`` and the outcome as it came in ``raw``. Its own
    ``outcome`` is ``unknown``, so a ``match`` on ``outcome`` still works for the known
    ones. Serialized, it is the outcome as it came: its own ``outcome``, no
    ``original_outcome``. A writer never sends one.
    """

    model_config = ConfigDict(frozen=True)

    outcome: Literal["unknown"] = "unknown"
    original_outcome: str
    raw: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def wrap_wire_outcome(cls, value: object) -> object:
        return _read_raw_variant(value, "outcome", _CALLBACK_OUTCOMES)

    @model_serializer
    def write_wire_outcome(self) -> dict[str, JsonValue]:
        return _write_raw_variant(self.raw, "outcome", self.original_outcome)


def _callback_outcome_variant(value: object) -> str | None:
    return _variant_tag(value, "outcome", _CALLBACK_OUTCOMES)


type CallbackOutcome = Annotated[
    Annotated[AnsweredCallbackOutcome, Tag("answered")]
    | Annotated[CancelledCallbackOutcome, Tag("cancelled")]
    | Annotated[FailedCallbackOutcome, Tag("failed")]
    | Annotated[UnknownCallbackOutcome, Tag("unknown")],
    Discriminator(_callback_outcome_variant),
]

_CALLBACK_OUTCOMES = _known_tags(CallbackOutcome)
