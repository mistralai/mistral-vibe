"""Stateless procedures for the App Server Session Protocol."""

from collections.abc import Sequence
from typing import Annotated, Literal, Self, cast

from pydantic import (
    ConfigDict,
    Discriminator,
    Field,
    JsonValue,
    Tag,
    field_validator,
    model_validator,
)

from ....session_values import (
    EXPERIMENTAL,
    REQUEST_CONTEXT,
    EncryptedValue,
    UnknownValue,
    sealed_variant,
)
from ..models.base import SessionModel
from ..models.callbacks import CallbackResult, EncryptedCallbackResult, TreeCallback
from ..models.common import (
    DEFAULT_INTERRUPT_REASON,
    AbsolutePath,
    AppToolCallId,
    EventId,
    HistoryEntryId,
    OutputType,
    ProtocolError,
    SessionId,
    TurnId,
)
from ..models.configuration import (
    AgentHarnessState,
    InstructionsContent,
    InstructionsKey,
    KeyedInstructions,
    PartialAgentHarnessState,
)
from ..models.content import ContentBlock, TextContentBlock, refuse_unsupported_blocks
from ..models.events import EventBatch
from ..models.history import HistoryEntry, HistoryImportEntry
from ..models.state import (
    BackgroundProcess,
    ListPageRequest,
    Page,
    PageRequest,
    Session,
    SessionState,
    TurnState,
)

type Capability = dict[str, JsonValue]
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
type Procedure = Literal[
    "app_server/info",
    "app_server/subagents/list",
    "app_server/session/start",
    "app_server/session/fork",
    "app_server/session/compact",
    "app_server/session/history/clear",
    "app_server/session/read",
    "app_server/session/history/list",
    "app_server/session/turns/list",
    "app_server/session/message/send",
    "app_server/session/instructions/upsert",
    "app_server/session/instructions/delete",
    "app_server/session/turn/start",
    "app_server/session/turn/steer",
    "app_server/session/turn/interrupt",
    "app_server/session/cancel",
    "app_server/session/config/read",
    "app_server/session/config/write",
    "app_server/session/tool/call",
    "app_server/session/tools/refresh",
    "app_server/session/plugin/info",
    "app_server/session/plugin/reload",
    "app_server/session/plugins/set",
    "app_server/session/callback/result",
    "app_server/session/callbacks/tree",
    "app_server/session/events/read",
    "app_server/session/backgroundProcess/output",
    "app_server/session/backgroundProcess/stop",
    "app_server/catalog/list",
    "app_server/catalog/rename",
    "app_server/catalog/archive",
    "app_server/catalog/delete",
    "app_server/branching/rewind",
    "app_server/branching/filesystem/rewind/read",
    "app_server/branching/filesystem/rewind/restoreFiles",
    "app_server/scheduling/loops/list",
    "app_server/scheduling/loops/create",
    "app_server/scheduling/loops/delete",
    "app_server/scheduling/loops/clear",
    "app_server/worker/read",
    "app_server/worker/wait",
    "app_server/worker/context/add",
    "app_server/worker/shellCommand",
    "app_server/worker/shellCommand/interrupt",
    "app_server/workspacePolicy/trust/read",
    "app_server/workspacePolicy/trust/decide",
    "app_server/workspacePolicy/trust/untrustedConfig",
    "app_server/workspacePolicy/prompt/prepare",
    "app_server/configuration/write",
    "app_server/configuration/schema/read",
    "app_server/configuration/fields/read",
    "app_server/configuration/proxy/read",
    "app_server/configuration/proxy/write",
    "app_server/configuration/reload",
    "app_server/configuration/thinking/write",
    "app_server/diagnostics/logs/read",
    "app_server/agentCatalog/switch",
    "app_server/agentCatalog/install",
    "app_server/connectorCatalog/auth/read",
    "app_server/connectorCatalog/refresh",
    "app_server/mcpManagement/read",
    "app_server/mcpManagement/refresh",
    "app_server/mcpManagement/toggle",
    "app_server/mcpManagement/add",
    "app_server/mcpManagement/logout",
    "app_server/mcpManagement/login",
    "app_server/codeReview/state",
    "app_server/codeReview/baseline",
    "app_server/codeReview/turnDiff",
    "app_server/codeReview/hunks",
    "app_server/codeReview/approve",
    "app_server/codeReview/revert",
    "app_server/vibeCodeWeb/projects/open",
    "app_server/vibeCodeWeb/projects/loadMore",
    "app_server/vibeCodeWeb/projects/create",
    "app_server/vibeCodeWeb/projects/select",
    "app_server/vibeCodeWeb/projects/unlink",
    "app_server/vibeCodeWeb/projects/cancel",
    "app_server/vibeCodeWeb/projects/recover",
    "app_server/account/read",
    "app_server/account/identity/read",
    "app_server/telemetry/record",
    "app_server/feedback/shouldShow",
    "app_server/feedback/record",
    "app_server/narration/summarize",
]

APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES: tuple[Procedure, ...] = (
    "app_server/session/start",
    "app_server/session/fork",
    "app_server/session/history/clear",
    "app_server/session/read",
    "app_server/session/history/list",
    "app_server/session/turns/list",
    "app_server/session/message/send",
    "app_server/session/instructions/upsert",
    "app_server/session/instructions/delete",
    "app_server/session/turn/start",
    "app_server/session/turn/steer",
    "app_server/session/turn/interrupt",
    "app_server/session/config/read",
    "app_server/session/config/write",
    "app_server/session/tool/call",
    "app_server/session/callback/result",
    "app_server/session/callbacks/tree",
    "app_server/session/events/read",
)

APP_SERVER_SESSION_PROTOCOL_PROCEDURES: tuple[Procedure, ...] = (
    *APP_SERVER_SESSION_IMPLEMENTED_PROCEDURES,
    "app_server/session/compact",
    "app_server/session/tools/refresh",
    "app_server/session/plugin/info",
    "app_server/session/plugin/reload",
    "app_server/session/cancel",
    "app_server/session/backgroundProcess/output",
    "app_server/session/backgroundProcess/stop",
)

APP_SERVER_CAPABILITY_PROCEDURES: dict[str, tuple[Procedure, ...]] = {
    "app_server/subagents": ("app_server/subagents/list",),
    "app_server/catalog": (
        "app_server/catalog/list",
        "app_server/catalog/rename",
        "app_server/catalog/archive",
        "app_server/catalog/delete",
    ),
    "app_server/branching": ("app_server/branching/rewind",),
    "app_server/branching/filesystem": (
        "app_server/branching/filesystem/rewind/read",
        "app_server/branching/filesystem/rewind/restoreFiles",
    ),
    "app_server/scheduling": (
        "app_server/scheduling/loops/list",
        "app_server/scheduling/loops/create",
        "app_server/scheduling/loops/delete",
        "app_server/scheduling/loops/clear",
    ),
    "app_server/worker": (
        "app_server/worker/read",
        "app_server/worker/wait",
        "app_server/worker/context/add",
        "app_server/worker/shellCommand",
        "app_server/worker/shellCommand/interrupt",
    ),
    "app_server/workspacePolicy": (
        "app_server/workspacePolicy/trust/read",
        "app_server/workspacePolicy/trust/decide",
        "app_server/workspacePolicy/trust/untrustedConfig",
        "app_server/workspacePolicy/prompt/prepare",
    ),
    "app_server/configuration": (
        "app_server/configuration/write",
        "app_server/configuration/schema/read",
        "app_server/configuration/fields/read",
        "app_server/configuration/proxy/read",
        "app_server/configuration/proxy/write",
        "app_server/configuration/reload",
        "app_server/configuration/thinking/write",
    ),
    "app_server/diagnostics": ("app_server/diagnostics/logs/read",),
    "app_server/agentCatalog": (
        "app_server/agentCatalog/switch",
        "app_server/agentCatalog/install",
    ),
    "app_server/connectorCatalog": (
        "app_server/connectorCatalog/auth/read",
        "app_server/connectorCatalog/refresh",
    ),
    "app_server/mcpManagement": (
        "app_server/mcpManagement/read",
        "app_server/mcpManagement/refresh",
        "app_server/mcpManagement/toggle",
        "app_server/mcpManagement/add",
        "app_server/mcpManagement/logout",
        "app_server/mcpManagement/login",
    ),
    "app_server/codeReview": (
        "app_server/codeReview/state",
        "app_server/codeReview/baseline",
        "app_server/codeReview/turnDiff",
        "app_server/codeReview/hunks",
        "app_server/codeReview/approve",
        "app_server/codeReview/revert",
    ),
    "app_server/vibeCodeWeb": (
        "app_server/vibeCodeWeb/projects/open",
        "app_server/vibeCodeWeb/projects/loadMore",
        "app_server/vibeCodeWeb/projects/create",
        "app_server/vibeCodeWeb/projects/select",
        "app_server/vibeCodeWeb/projects/unlink",
        "app_server/vibeCodeWeb/projects/cancel",
        "app_server/vibeCodeWeb/projects/recover",
    ),
    "app_server/account": (
        "app_server/account/read",
        "app_server/account/identity/read",
    ),
    "app_server/telemetry": ("app_server/telemetry/record",),
    "app_server/feedback": (
        "app_server/feedback/shouldShow",
        "app_server/feedback/record",
    ),
    "app_server/narration": ("app_server/narration/summarize",),
}


def app_server_capability(procedures: Sequence[Procedure]) -> Capability:
    return {"version": 1, "procedures": cast(JsonValue, list(procedures))}


def app_server_capabilities() -> dict[str, Capability]:
    return {
        namespace: app_server_capability(procedures)
        for namespace, procedures in APP_SERVER_CAPABILITY_PROCEDURES.items()
    }


class RequestEnvelope[ParamsT: SessionModel](SessionModel):
    """Transport request whose ID only correlates its response."""

    id: str
    method: Procedure
    params: ParamsT


class ResponseEnvelope[ResultT: SessionModel](SessionModel):
    id: str
    result: ResultT | None = None
    error: ProtocolError | None = None


def validate_request[ModelT: SessionModel](model: type[ModelT], value: object) -> ModelT:
    """Validate client wire data with strict server-side extra-field handling."""

    return model.model_validate(
        value,
        by_alias=True,
        by_name=False,
        extra="forbid",
        context=REQUEST_CONTEXT,
    )


class ClientInfo(SessionModel):
    name: str
    version: str
    title: str | None = None


class ServerInfo(SessionModel):
    name: str
    version: str


class PluginComponent(SessionModel):
    kind: PluginComponentKind
    name: str
    source_path: AbsolutePath | None = None
    config: dict[str, JsonValue] = Field(default_factory=dict)


class PluginInfo(SessionModel):
    workdir: AbsolutePath | None = None
    components: list[PluginComponent] = Field(default_factory=list)
    raw: dict[str, JsonValue] = Field(default_factory=dict)


class InfoParams(SessionModel):
    client_info: ClientInfo | None = None
    capabilities: dict[str, Capability] = Field(default_factory=dict)


class InfoResponse(SessionModel):
    server_info: ServerInfo
    capabilities: dict[str, Capability] = Field(default_factory=dict)


class ContextMessage(SessionModel):
    """Context for the model sent with a user message.

    The model gets it in a `<Context>` block at the start of the user message. Public
    history records it after the user message, as a `context` message of kind `input`,
    when the Session accepts the message.
    """

    content: Annotated[list[ContentBlock], Field(min_length=1)]

    @field_validator("content")
    @classmethod
    def _refuse_blank_text(cls, content: list[ContentBlock]) -> list[ContentBlock]:
        return _require_non_blank_text(content, "A context message")

    @field_validator("content")
    @classmethod
    def _refuse_unsupported_blocks(cls, content: list[ContentBlock]) -> list[ContentBlock]:
        return refuse_unsupported_blocks(content)


class UserMessageInput(SessionModel):
    """A user message sent to a Session."""

    message: Annotated[list[ContentBlock], Field(min_length=1)]
    context_messages: list[ContextMessage] = Field(default_factory=list)

    @field_validator("message")
    @classmethod
    def _refuse_blank_text(cls, message: list[ContentBlock]) -> list[ContentBlock]:
        return _require_non_blank_text(message, "A user message")

    @field_validator("message")
    @classmethod
    def _refuse_unsupported_blocks(cls, message: list[ContentBlock]) -> list[ContentBlock]:
        return refuse_unsupported_blocks(message)


def _require_non_blank_text(content: list[ContentBlock], subject: str) -> list[ContentBlock]:
    if all(isinstance(block, TextContentBlock) and not block.text.strip() for block in content):
        raise ValueError(f"{subject} needs a content block that is not blank text")
    return content


class InitialTurn(UserMessageInput):
    """The message that starts the first Turn of a Session in `app_server/session/start`."""

    message_entry_id: HistoryEntryId | None = Field(
        default=None,
        description=(
            "The ID of the first user message entry. When omitted, the host names it as it names a "
            "`turn/start` message without one: the Agents SDK Worker uses the Turn ID."
        ),
    )


class SessionStartParams(SessionModel):
    idempotency_key: str | None = None
    agent_config: AgentHarnessState
    history: list[HistoryImportEntry] = Field(
        default_factory=list,
        description=(
            "Entries that seed the new Session: the model sees them, and they open its history "
            "as `history:import:<i>`. Each `tool_result` answers one earlier `tool_call` with "
            "the same `toolCallId`, with no user or system message between them, and a call "
            "reuses the `toolCallId` of an earlier call only once that call is no longer open. A "
            "start refused for a bad entry names it as `history[<i>]`. A `tool_call` with no "
            "`tool_result` is accepted: after its run of consecutive `tool_call` entries, the "
            "history gets an interrupted `tool_result` with an `error`, "
            "`history:import:<i>:interrupted`, which the model reads. Entries are indexed in "
            "that order. Experimental: a minor release may change the interrupted entry's ID "
            "and its `error`."
        ),
    )
    session_inputs: Annotated[dict[str, JsonValue], Field(default_factory=dict)] = Field(
        default_factory=dict,
        description=(
            "Caller-supplied Session inputs keyed by input ID, fixed for the "
            "Session lifetime and delivered only to declared consumers."
        ),
    )
    initial_turn: InitialTurn | None = Field(
        default=None,
        description=(
            "Start the first Turn with the Session. A start retried with the same "
            "`idempotency_key` returns the same Turn, whatever its message: a host does "
            "not compare it with the first. Use a new key for a new start."
        ),
    )
    # Omitted when empty, so a server that predates the field accepts a default start.
    keyed_instructions: list[KeyedInstructions] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description=(
            "The instructions the Session starts with, delivered to the model in list order, "
            "each key once. Only the start reads them: change them with "
            "`app_server/session/instructions/upsert` and "
            "`app_server/session/instructions/delete`. A child Session starts with none."
        ),
    )

    @field_validator("keyed_instructions")
    @classmethod
    def reject_repeated_instructions_keys(
        cls, value: list[KeyedInstructions]
    ) -> list[KeyedInstructions]:
        seen: set[str] = set()
        repeated: set[str] = set()
        for instructions in value:
            if instructions.key in seen:
                repeated.add(instructions.key)
            seen.add(instructions.key)
        if repeated:
            raise ValueError(f"keyed_instructions repeat key(s): {', '.join(sorted(repeated))}")
        return value


class SessionStartResponse(SessionModel):
    state: SessionState
    last_event_id: EventId
    initial_turn: TurnState | None = Field(
        default=None,
        description="The first Turn, if the Session was started with `initial_turn`.",
    )


class SessionForkParams(SessionModel):
    """Fork a Session: copy its conversation, through an ended Turn, into a new Session.

    The fork copies whole Turns of the source, through `after_turn_id`, into a new Session;
    the source does not change. A running Turn is never copied, and the source is not
    interrupted. A refusal creates nothing: `SessionForkRejectedError` when the source
    cannot be forked there (its `code` says why), `SessionTurnActiveError` when, on the
    local host, `after_turn_id` is omitted while a compaction during the running Turn has
    merged the ended Turns with it, or while the source's conversation was saved before Turns
    were labelled (retry once it ends), `SessionConfigRejectedError` when the fork
    cannot take `agent_config` (`immutable_field`, `invalid_workdir`, `context_does_not_fit`
    or `invalid_config`), and `ChildSessionProcedureRefusedError` when the source is a
    subagent's Session.

    On a durable host, a fork is served for Sessions whose runs get their history back when
    they restart: those that serve subagents, and any Session of an agent whose own workers run
    `mistralai-agents` 1.3.0rc1 or later (not the shared worker). The fork starts with a new
    sandbox: the source's files are not copied, so the copied context can name files the fork
    does not have. Its model context is rebuilt from the stored history, as a restarted run's is:
    reasoning is kept as text, and injected context, notices and keyed instruction changes
    are not carried. When the history is over a restarted run's caps, the model context
    starts from the latest entries and a notice says how many were left out. A patched model
    is not checked against the copied context: the fork's first Turn compacts, or fails as
    any Session whose context outgrows its model."""

    idempotency_key: str | None = Field(
        default=None,
        description=(
            "Reusing a key returns the fork the first call created, whatever the rest of the "
            "request says. On the local host, it also returns the refusal the fork's creation "
            "ended with; a fork that was deleted answers `SESSION_NOT_FOUND`; and a repeat after "
            "the first call stopped before creating the fork creates it as the repeat asks. On a "
            "durable host, a fork that was deleted, which a fork that could not read its history "
            "does to itself, is created anew; and a repeat after the first call stopped before "
            "the fork's record was created is checked and created as its own request asks. A "
            "refusal of the cut or of `agent_config` keeps no key. Use a new key for a new fork. "
            "A durable host requires a key: its fork can exist before the request is answered, and "
            "only a repeat with the same key finds it."
        ),
    )
    source_session_id: SessionId = Field(description="The Session to fork.")
    agent_config: PartialAgentHarnessState | None = Field(
        default=None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Changes to the source's configuration for the fork: the given fields replace the "
            "source's values, and the keys given in `completion` and `compactionCompletion` "
            "replace those keys only. When omitted, the fork has the source's configuration. "
            "A host refuses a field it cannot change on a running Session with "
            "`immutable_field`, a `workdir` that is not an absolute path to a directory with "
            "`invalid_workdir`, a model the copied context does not fit with "
            "`context_does_not_fit` (local host only), and a configuration that cannot run "
            "with `invalid_config`. On a durable host, only `completion.model`, "
            "`completion.reasoning_effort`, `completion.temperature` and "
            "`autoCompactThreshold` can be changed, and null on one that accepts it drops the "
            "fork's own value, so the fork runs with the value the agent sets."
        ),
    )
    after_turn_id: TurnId | None = Field(
        default=None,
        description=(
            "The last Turn the fork copies, included; it must have ended. When omitted, the "
            "fork copies through the source's last ended Turn."
        ),
    )


class SessionForkResponse(SessionModel):
    state: SessionState
    last_event_id: EventId


class SessionCompactParams(SessionModel):
    session_id: SessionId
    instructions: str | None = None
    history: PageRequest | None = Field(
        default=None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "A page of the history in the response's state instead of all of it, as for "
            "`app_server/session/read`."
        ),
    )
    turns: PageRequest | None = Field(
        default=None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "A page of the Turns in the response's state instead of all of them, as for "
            "`app_server/session/read`."
        ),
    )


class SessionCompactResponse(SessionModel):
    state: SessionState
    last_event_id: EventId
    summary: str | None = None


class SessionHistoryClearParams(SessionModel):
    idempotency_key: str | None = None
    session_id: SessionId


class SessionHistoryClearResponse(SessionModel):
    source_session_id: SessionId
    state: SessionState
    last_event_id: EventId


class BranchingRewindParams(SessionModel):
    """Rewind a Session in place to just before one of its user messages.

    `before_message_entry_id` names a user-message entry: one that started a Turn or steered
    one. The rewind removes that message and every history entry after it, from the model's
    context and from the public history, and keeps the Session ID. Rewinding at a steering
    message keeps the part of its Turn before it. Nothing else goes back: the model last
    selected stays selected, usage already spent stays counted, and files are not restored.
    The removed events stay in the event log, but a rewind cannot be undone.

    A Session with work in progress (a running Turn, an open callback, queued messages, or,
    under `running_processes="refuse"`, a running background process) refuses the rewind with
    `SessionBusyError` and changes nothing: that error only ever means the rewind did not
    happen. Under `running_processes="stop"`, the Session validates the rewind first and then
    stops running background processes before cutting history; if stopping a process fails,
    the procedure raises `SessionBackgroundProcessError` rather than `SessionBusyError`,
    leaving history unchanged while any process already stopped remains stopped. A rewind to
    before the latest compaction, or one whose history the model context does not line up with,
    is rejected with
    `SessionRewindRejectedError` and changes nothing. The model context keeps what came before
    the message: messages and system messages a Session started with, and the instructions set
    before it. A rewind to a message a `pre_agent_turn` Hook skipped or rewrote works. A rewind
    the Session saved but cannot answer yet, because it has not published its updates, fails
    with `SessionRewindPendingError`: it has happened. A subagent's Session is refused. Reusing
    `idempotency_key` returns the first answer without rewinding again."""

    idempotency_key: Annotated[str, Field(min_length=1)] | None = None
    session_id: SessionId
    before_message_entry_id: HistoryEntryId
    running_processes: Literal["refuse", "stop"] = Field(
        default="refuse",
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental. What to do when background processes are still running: `refuse` "
            "(the default) raises `SessionBusyError`; `stop` validates the rewind first, stops "
            "running processes without starting a Turn, and reconciles their notices with the cut."
        ),
    )


class BranchingRewindResponse(SessionModel):
    """The rewound Session, and the user message the rewind removed.

    `rewound_message_entry` is the removed entry as it was, with its text and attachments, so
    a client can put it back in its composer. It is typed as any history entry so that a host
    whose entries are encrypted can return its sealed form: narrow on its `type` (`message`,
    or `encrypted` to decrypt as for any history read).
    """

    state: SessionState
    last_event_id: EventId
    rewound_message_entry: HistoryEntry


class SessionReadParams(SessionModel):
    session_id: SessionId
    history: PageRequest | None = None
    turns: PageRequest | None = None


class SubagentsListParams(SessionModel):
    parent_session_id: SessionId
    page: ListPageRequest = Field(default_factory=ListPageRequest)


class SubagentSession(SessionModel):
    """A direct child link with an ordinary Session summary, listed newest first."""

    session: Session
    name: str
    config_name: str | None = None
    agent_path: str


class SubagentsListResponse(Page[SubagentSession]):
    pass


class RootsScope(SessionModel):
    type: Literal["roots"] = "roots"


class DirectChildrenScope(SessionModel):
    type: Literal["direct_children"] = "direct_children"
    parent_session_id: SessionId


class TreeScope(SessionModel):
    type: Literal["tree"] = "tree"
    root_session_id: SessionId


type SessionCatalogScope = Annotated[
    RootsScope | DirectChildrenScope | TreeScope, Field(discriminator="type")
]


class CatalogListParams(SessionModel):
    scope: SessionCatalogScope = Field(default_factory=RootsScope)
    include_archived: bool = False
    page: ListPageRequest = Field(default_factory=ListPageRequest)


class CatalogListResponse(Page[Session]):
    pass


class CatalogRenameParams(SessionModel):
    session_id: SessionId
    title: str | None = Field(max_length=255)


class CatalogRenameResponse(SessionModel):
    session: Session


class CatalogArchiveParams(SessionModel):
    session_id: SessionId
    archived: bool = True


class CatalogArchiveResponse(SessionModel):
    session: Session


class CatalogDeleteParams(SessionModel):
    """Delete a root Session and all its subagent Sessions.

    A running Session is stopped first, as `app_server/session/cancel` does. The Python
    runtime's Host refuses a subagent's Session with `ChildSessionProcedureRefusedError`,
    an unknown Session with the code `session_not_found`, a tree whose root or subagent
    another process holds with the code `session_in_use`, and a tree with a saved Session
    it cannot read with the code `session_unreadable`; these refusals change nothing. The
    Vibe session Runtime's Host keeps its own errors, as the Session API spec README says.
    A delete that fails partway leaves the root stopped, and another delete of it finishes
    the deletion.
    """

    session_id: SessionId


class CatalogDeleteResponse(SessionModel):
    """The deleted root Session, and every Session the delete removed.

    `treeSessionIds` lists every deleted Session, the root last; the subagent IDs before it
    are sorted only so the list is stable.
    """

    session_id: SessionId
    tree_session_ids: Annotated[list[SessionId], Field(min_length=1)]


class SessionReadResponse(SessionModel):
    state: SessionState
    last_event_id: EventId


# The cursors of a history page name entry indexes, which a rewind leaves gaps between: a cursor
# names the entries before it, or from it, and one in a gap names the next entry.
class SessionHistoryListParams(SessionModel):
    session_id: SessionId
    turn_id: TurnId | None = None
    page: PageRequest = Field(default_factory=PageRequest)


class SessionHistoryListResponse(SessionModel):
    page: Page[HistoryEntry]


class SessionTurnsListParams(SessionModel):
    session_id: SessionId
    page: PageRequest = Field(default_factory=PageRequest)


class SessionTurnsListResponse(SessionModel):
    page: Page[TurnState]


class MessageSendInput(SessionModel):
    """What `message/send` sends: a user message, model-only context, or both.

    Context sent without a message starts a Turn when none runs, and steers
    (extends) the running Turn otherwise. Public history shows it only for a
    Turn it starts, as that Turn's first entries.
    """

    message: Annotated[list[ContentBlock], Field(min_length=1)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    context_messages: list[ContextMessage] = Field(default_factory=list)
    # Names the message, so only a send with one sets it.
    message_entry_id: HistoryEntryId | None = None

    @field_validator("message")
    @classmethod
    def _refuse_blank_text(cls, message: list[ContentBlock] | None) -> list[ContentBlock] | None:
        return None if message is None else _require_non_blank_text(message, "A user message")

    @field_validator("message")
    @classmethod
    def _refuse_unsupported_blocks(
        cls, message: list[ContentBlock] | None
    ) -> list[ContentBlock] | None:
        return None if message is None else refuse_unsupported_blocks(message)

    @model_validator(mode="after")
    def _require_input(self) -> Self:
        if self.message is None and not self.context_messages:
            raise ValueError("A send needs a message or a context message")
        if self.message is None and self.message_entry_id is not None:
            raise ValueError("A send without a message has no message entry ID")
        return self


class MessageSendParams(MessageSendInput):
    """Send one user message; the Session starts a Turn or steers the active one.

    It needs a `message`, `context_messages`, or both. Context messages alone
    start or steer a Turn as a message does, and take no `message_entry_id`.

    A repeat of `idempotency_key` returns the original receipt, whatever its
    message, entry ID, or context messages: a host does not compare them with
    the first send. Use a new key for each send.
    """

    idempotency_key: str | None = None
    session_id: SessionId
    # The schema the answer of the Turn this message starts must match. A message that steers
    # the active Turn carries none or that Turn's own.
    output_type: OutputType | EncryptedValue | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _require_message_for_output_type(self) -> Self:
        if self.message is None and self.output_type is not None:
            raise ValueError("A message/send without a message has no output type")
        return self


class MessageSendResponse(SessionModel):
    """Receipt for an accepted send and the Turn its message joined.

    `steered` is true when the message joined the running Turn and false when it
    started that Turn. A host that does not report it leaves it out. A send of
    context only names no entry. It names the Turn it started or steered. While
    the Session stops, it starts and steers no Turn, so it leaves all three out.
    """

    message_entry_id: HistoryEntryId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    turn_id: TurnId | None = Field(default=None, exclude_if=lambda value: value is None)
    steered: bool | None = Field(default=None, exclude_if=lambda value: value is None)


class InstructionsUpsertParams(SessionModel):
    """Set the instructions held under `key`, replacing any text the key held.

    It starts no Turn and extends none: the running Turn's model reads the change at its next
    call, or the next Turn's first call reads it when no Turn runs. The model reads the text in
    an `<Instructions key="...">` note, so it sees the key, and a note replacing live text says
    the earlier text no longer applies. When the Session compacts its history, the model keeps
    each live key once, with its newest text, right after the system prompt. The Session refuses
    instructions that would not fit the room it gives them, and applies nothing. An in-place
    rewind keeps the instructions set before the message it rewinds to and undoes later changes.

    Reusing `idempotency_key` returns the first answer without applying the change again.

    In an encrypted Session, the client sends `content` as a sealed value (`EncryptedValue`), and
    `key` stays in plain text. That form is experimental: a minor release can change it without a
    compatibility path.
    """

    idempotency_key: Annotated[str, Field(min_length=1)] | None = None
    session_id: SessionId
    key: InstructionsKey
    content: InstructionsContent | EncryptedValue


class InstructionsUpsertResponse(SessionModel):
    accepted: Literal[True] = True


class InstructionsDeleteParams(SessionModel):
    """Remove the instructions held under `key`; the model reads that they no longer apply.

    After a compaction nothing of them is left. A key that holds no instructions changes
    nothing. Reusing `idempotency_key` returns the
    first answer without applying the change again.
    """

    idempotency_key: Annotated[str, Field(min_length=1)] | None = None
    session_id: SessionId
    key: InstructionsKey


class InstructionsDeleteResponse(SessionModel):
    accepted: Literal[True] = True


class TurnStartParams(UserMessageInput):
    idempotency_key: str | None = None
    session_id: SessionId
    message_entry_id: HistoryEntryId | None = None
    # Every agent model call of this Turn must answer with JSON that follows this schema.
    output_type: OutputType | EncryptedValue | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class TurnStartResponse(SessionModel):
    turn: TurnState
    last_event_id: EventId


class TurnSteerParams(MessageSendInput):
    """Steer the running Turn `expected_turn_id` with a user message, context, or both.

    A steer of context only, without `message`, never starts or extends a Turn:
    while that Turn runs, its model reads the context at its next call, or the
    next Turn's first call when it ends first. When that Turn does not run, the
    context waits for the next Turn's start instead of being refused as stale.
    """

    idempotency_key: str | None = None
    session_id: SessionId
    expected_turn_id: TurnId


class TurnSteerResponse(SessionModel):
    accepted: Literal[True] = True
    last_event_id: EventId


class TurnInterruptParams(SessionModel):
    session_id: SessionId
    expected_turn_id: TurnId
    reason: str = DEFAULT_INTERRUPT_REASON


class TurnInterruptResponse(SessionModel):
    accepted: Literal[True] = True
    last_event_id: EventId


class SessionCancelParams(SessionModel):
    idempotency_key: str | None = None
    session_id: SessionId
    reason: str = "cancel requested"


class SessionCancelResponse(SessionModel):
    accepted: Literal[True] = True


class ConfigReadParams(SessionModel):
    session_id: SessionId


class ConfigReadResponse(SessionModel):
    config: AgentHarnessState


class ConfigWriteParams(SessionModel):
    session_id: SessionId
    config: AgentHarnessState


class ConfigWriteResponse(SessionModel):
    config: AgentHarnessState
    last_event_id: EventId


class PluginInfoParams(SessionModel):
    session_id: SessionId


class PluginInfoResponse(SessionModel):
    info: PluginInfo


class PluginReloadParams(SessionModel):
    session_id: SessionId


class PluginReloadResponse(SessionModel):
    info: PluginInfo
    last_event_id: EventId


class ToolCallParams(SessionModel):
    """Call one plugin tool outside the model's turns, as an MCP App's View does on a user
    action. Experimental: a minor release can change it."""

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    session_id: SessionId
    # The tool's group, its plugin server's namespace, and its name, as the model calls it.
    tool_group: Annotated[str, Field(min_length=1)]
    tool_name: Annotated[str, Field(min_length=1)]
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    # Names the call in the tool's logs and its server's request.
    call_id: AppToolCallId


class ToolCallResponse(SessionModel):
    """What the tool returned: its MCP content blocks and structured content, or its error.
    Experimental."""

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    content: list[dict[str, JsonValue]] = Field(default_factory=list)
    structured_content: JsonValue = None
    is_error: bool = False
    error_message: str | None = None


class ToolsRefreshParams(SessionModel):
    """List the tools of some MCP servers, or of the connector catalog, of a running Session
    again, when the caller knows they changed: a server added a tool, or the user connected a
    connector. Experimental: a minor release can change it.

    It names at least one MCP server, or the connector catalog. Every other server keeps the
    tools it has. When the listing gives the tools the Session already has, nothing changes,
    so the model's cached prompt stays. During a Turn, the new tools reach the model at the
    Turn's next step. A server the Session does not have fails the request. When other
    changes of the Session's tools keep landing while it lists, the request fails with
    `SessionBusyError` and installs nothing: send it again.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    session_id: SessionId
    # The MCP servers to list again, each by its `id` in the agent configuration's `mcps`, or
    # by its key there when it sets no `id`.
    mcps: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)
    # List the connector catalog again: the connectors the user has, and their tools.
    connector_catalog: bool = False

    @model_validator(mode="after")
    def _require_something_to_list(self) -> Self:
        if not self.mcps and not self.connector_catalog:
            raise ValueError(
                "A tools refresh names at least one MCP server, or the connector catalog"
            )
        return self


class ToolsRefreshResponse(SessionModel):
    """What a tools refresh did. Experimental.

    `outcome`: `installed` when the Session now has the tools listed; `unchanged` when they
    were the tools it had, or every listing failed. A server or connector whose listing
    failed keeps the tools it had.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    outcome: Literal["installed", "unchanged"] | UnknownValue
    # The MCP servers asked for whose listing failed.
    failed_mcps: list[str] = Field(default_factory=list)
    # The connector catalog was asked for, and its listing failed or said the connectors'
    # tools are unavailable.
    connector_catalog_failed: bool = False
    # The ids of the connectors the user has that the listing found unavailable.
    unavailable_connectors: list[str] = Field(default_factory=list)


class CallbackResultParams(SessionModel):
    session_id: SessionId
    # In an encrypted Session, an EncryptedCallbackResult (experimental).
    result: Annotated[
        Annotated[CallbackResult, Tag("plain")]
        | Annotated[EncryptedCallbackResult, Tag("encrypted")],
        Discriminator(sealed_variant),
    ]


class CallbackResultResponse(SessionModel):
    accepted: Literal[True] = True
    last_event_id: EventId


class CallbacksTreeParams(SessionModel):
    """List the open callbacks of one Session and of all its descendants."""

    session_id: SessionId


class CallbacksTreeResponse(SessionModel):
    """Open callbacks of a Session tree.

    Ordered by owner (the addressed Session first, then descendants by agent path), then by
    the order each callback opened. A watch delivers the full list again on every change.
    """

    session_id: SessionId
    callbacks: list[TreeCallback]


class EventsReadParams(SessionModel):
    """Read one Session strictly after an opaque event ID, then follow its live tail."""

    session_id: SessionId
    after_event_id: EventId | None = None
    batch_size: Annotated[int, Field(ge=1)] = 100


class EventsReadResponse(SessionModel):
    batch: EventBatch


class BackgroundProcessOutputParams(SessionModel):
    """Follow one background process's output: its past output, then new output as written.

    A streaming procedure, like `app_server/session/events/read`. The stream ends after the chunk
    whose `ended` is true, or with an error if the Runtime closes before the process ends.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    session_id: SessionId
    process_id: str
    after_cursor: str | None = Field(
        default=None,
        description=(
            "The opaque `cursor` of the last chunk received, to resume after it. Omitted, the "
            "stream starts from the oldest output still kept."
        ),
    )


class BackgroundProcessOutputChunk(SessionModel):
    """One chunk of a background process's output, as raw bytes.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    output_base64: str = Field(description="The output bytes, base64-encoded and not decoded.")
    cursor: str = Field(
        description="Opaque; pass it as `afterCursor` to resume the stream after this chunk."
    )
    truncated_before: bool = Field(
        default=False,
        description=(
            "Output before this chunk was discarded, and the stream skipped it: the stream "
            "started before the output still kept, or the reader fell behind."
        ),
    )
    ended: bool = Field(
        default=False,
        description="The process has ended and this chunk holds the last of its output.",
    )


class BackgroundProcessStopParams(SessionModel):
    """Stop one background process.

    A retry with the same `idempotencyKey` gets the first result.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    idempotency_key: str | None = None
    session_id: SessionId
    process_id: str


class BackgroundProcessStopResponse(SessionModel):
    """The process once it has ended. A process that had already ended is returned as it is.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    process: BackgroundProcess
    last_event_id: EventId
