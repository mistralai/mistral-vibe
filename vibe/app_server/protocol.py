from __future__ import annotations

import base64
import binascii
from enum import StrEnum, auto
from functools import cache
from typing import Annotated, Any, Final, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    JsonValue,
    PrivateAttr,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

from vibe.app_server._connection_protocol import (
    APP_SERVER_PROTOCOL_VERSION as APP_SERVER_PROTOCOL_VERSION,
    CallbackKind as CallbackKind,
    CliAuthMechanism as CliAuthMechanism,
    ClientAccount as ClientAccount,
    ClientCapabilities as ClientCapabilities,
    ClientHookCapability as ClientHookCapability,
    ClientHookDecision as ClientHookDecision,
    ClientHookDefinitionParams as ClientHookDefinitionParams,
    ClientHookErrorPolicy as ClientHookErrorPolicy,
    ClientHookInputParams as ClientHookInputParams,
    ClientHookInvokeParams as ClientHookInvokeParams,
    ClientHookInvokeResponse as ClientHookInvokeResponse,
    ClientHookType as ClientHookType,
    ClientInfo as ClientInfo,
    ClientToolCapability as ClientToolCapability,
    ClientToolMethod as ClientToolMethod,
    ClientToolReadTextFileParams as ClientToolReadTextFileParams,
    ClientToolReadTextFileResponse as ClientToolReadTextFileResponse,
    ClientToolTerminalCreateParams as ClientToolTerminalCreateParams,
    ClientToolTerminalCreateResponse as ClientToolTerminalCreateResponse,
    ClientToolTerminalOutputResponse as ClientToolTerminalOutputResponse,
    ClientToolTerminalParams as ClientToolTerminalParams,
    ClientToolTerminalWaitResponse as ClientToolTerminalWaitResponse,
    ClientToolWriteTextFileParams as ClientToolWriteTextFileParams,
    ConnectionEnvironment as ConnectionEnvironment,
    InitializeParams as InitializeParams,
    InitializeResponse as InitializeResponse,
    PlatformCredentialsCapability as PlatformCredentialsCapability,
    PlatformCredentialsInvalidatedParams as PlatformCredentialsInvalidatedParams,
    PlatformCredentialsRegistration as PlatformCredentialsRegistration,
    PlatformCredentialsResolveParams as PlatformCredentialsResolveParams,
    PlatformCredentialsResolveResponse as PlatformCredentialsResolveResponse,
    PlatformCredentialsSnapshot as PlatformCredentialsSnapshot,
    PlatformCredentialsUnavailable as PlatformCredentialsUnavailable,
    ServerInfo as ServerInfo,
    TransportKind as TransportKind,
)
from vibe.app_server._loop_schedule import (
    ScheduledLoopSchedule as ScheduledLoopSchedule,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server.config import ConfigView, ProxySettingsView
from vibe.app_server.models import (
    AccountView,
    AgentStatsSnapshot,
    AgentSummary,
    ApprovalPolicySummary,
    CallbackOutput,
    ConfigIssue,
    ConnectorCounts,
    ContentBlock,
    DebugLogPage,
    GrantScope,
    IdentityView,
    ImportHarness,
    ImportHarnessDiscovery,
    ImportJob,
    JsonPatchOperation,
    MCPState,
    MentionStats,
    MessageAnnotations as MessageAnnotations,
    PluginCatalogComponent as PluginCatalogComponent,
    PluginCatalogDropped as PluginCatalogDropped,
    PluginCatalogEntry as PluginCatalogEntry,
    PluginCatalogState,
    PluginComponent as PluginComponent,
    PluginComponentKind as PluginComponentKind,
    PluginInfo,
    PreparedPrompt,
    PublicCallbackEntry,
    PublicChildSession,
    PublicError,
    PublicGoal,
    PublicHistoryEntry,
    PublicRetryCategory,
    PublicSession,
    PublicSessionProject,
    PublicSessionState,
    PublicTurn,
    PublicTurnQueue,
    ScheduledLoop,
    SessionContentBlock,
    SessionEmbeddedResourceContentBlock as SessionEmbeddedResourceContentBlock,
    SessionImageContentBlock as SessionImageContentBlock,
    SessionLogSummary,
    SessionResourceLinkContentBlock as SessionResourceLinkContentBlock,
    SessionTextContentBlock as SessionTextContentBlock,
    SkillCatalogEntry,
    SkillDetailView,
    SkillSummary,
    SkillUpdateView,
    SkillVersionView,
    ToolSummary,
    TurnContextInputEntry as TurnContextInputEntry,
    TurnInputEntry,
    TurnUserInputEntry,
    UserDisplayContent,
    WorkspaceTrustDecision,
    WorkspaceTrustDetails,
    WorkspaceTrustStatus,
    validate_turn_input_entries,
)
from vibe.app_server.provider_auth import ProviderAuthView, ProviderCredentialSourceKind
from vibe.app_server.review import (
    ReviewFile,
    ReviewFileStatus,
    ReviewHunk,
    ReviewOwner,
    ReviewScope,
    ReviewTarget,
)
from vibe.utils.mcp import MCPAddTransport

SERVER_METHODS: tuple[str, ...] = (
    "account/read",
    "agents/list",
    "artifacts/list",
    "artifacts/markViewed",
    "artifacts/runAction",
    "artifacts/subscribe",
    "artifacts/sync",
    "callback/result",
    "config/browser_domains/allow",
    "config/effective/read",
    "config/fields/read",
    "config/proxy/read",
    "config/proxy/write",
    "config/model/write",
    "config/read",
    "config/reload",
    "config/schema",
    "config/subscribe",
    "config/pr_automations/read",
    "config/pr_automations/update",
    "config/telemetry/read",
    "config/telemetry/update",
    "config/write",
    "connectors/auth/read",
    "connectors/read",
    "connectors/refresh",
    "connector_catalog/auth/request",
    "connector_catalog/connect",
    "connector_catalog/read",
    "connector_catalog/refresh",
    "connector_catalog/toggle",
    "diagnostics/logs/read",
    "diagnostics/logLevel/read",
    "diagnostics/logLevel/write",
    "events/read",
    "feedback/record",
    "feedback/shouldShow",
    "session/history/get",
    "identity/read",
    "imports/discover",
    "imports/read",
    "imports/start",
    "goal/clear",
    "goal/get",
    "goal/set",
    "hooks/delete",
    "hooks/list",
    "hooks/save",
    "loops/clear",
    "loops/create",
    "loops/delete",
    "loops/list",
    "loops/pause",
    "loops/resume",
    "loops/run",
    "loops/preview",
    "loops/update",
    "mcp/add",
    "mcp/login",
    "mcp/logout",
    "mcp/read",
    "mcp/refresh",
    "mcp/toggle",
    "mcp_catalog/add",
    "mcp_catalog/login",
    "mcp_catalog/logout",
    "mcp_catalog/read",
    "mcp_catalog/refresh",
    "mcp_catalog/remove",
    "mcp_catalog/toggle",
    "mcp_local/servers/list",
    "mcp_local/tools/call",
    "mcp_local/tools/list",
    "narration/summarize",
    "plugin/info",
    "plugin/reload",
    "platformCredentials/headers",
    "plugins/local/details",
    "plugins/local/list",
    "plugins/local/setEnabled",
    "plugins/read",
    "plugin_catalog/read",
    "providerAuth/read",
    "projectLinks/inspectRoot",
    "projectLinks/resolveRoot",
    "projectLinks/unlink",
    "commands/list",
    "projects/create",
    "projects/link",
    "projects/list",
    "projects/remove",
    "projects/rename",
    "projects/retireCloud",
    "projects/setCloud",
    "projects/setRoots",
    "review/approve",
    "review/baseline",
    "review/hunks",
    "review/revert",
    "review/state",
    "review/turnDiff",
    "runtime/read",
    "session/agent/update",
    "session/approvalPolicy/update",
    "session/backgroundProcess/output",
    "session/backgroundProcess/stop",
    "session/clientLoss/update",
    "session/compact",
    "session/continue",
    "session/context/inject",
    "session/context/read",
    "session/cut/read",
    "session/delete",
    "session/fork",
    "session/history/clear",
    "session/history/list",
    "session/lease/subscribe",
    "session/leftTurns/interrupt",
    "session/leftTurns/read",
    "session/list",
    "session/log/read",
    "session/markAsSeen",
    "session/markAsUnseen",
    "session/mcpApp/callTool",
    "session/mcpApp/readResource",
    "session/move",
    "session/pendingCallback/answer",
    "session/pendingCallbacks/read",
    "session/pin",
    "session/archive",
    "session/read",
    "session/ready/read",
    "session/ready/wait",
    "session/relocate",
    "session/rememberedApprovals/list",
    "session/rememberedApprovals/revoke",
    "session/rename",
    "session/resume",
    "session/rewind",
    "session/rewind/read",
    "session/rewind/summarize",
    "session/scratchpad/read",
    "session/settings/update",
    "session/shellCommand",
    "session/sideQuestion",
    "session/start",
    "session/states/subscribe",
    "session/stop",
    "session/stored/subscribe",
    "session/subagents/interrupt",
    "session/subagents/read",
    "session/subagents/wait",
    "session/suggestPrompt",
    "session/title/update",
    "session/turns/list",
    "session/turnsInFlight/interrupt",
    "session/turnsInFlight/read",
    "session/view",
    "setup/logout",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
    "setup/oidc-probe",
    "setup/oidc-clear",
    "setup/oidc-headers",
    "setup/oidc-list-tenants",
    "setup/oidc-select-tenant",
    "setup/auth-status",
    "setup/sign-out",
    "setup/load-credential",
    "setup/status",
    "setup/browser-sign-in-start",
    "setup/browser-sign-in-complete",
    "setup/store-credential",
    "setup/submit-choices",
    "shell/interrupt",
    "shell/run",
    "skills/catalog",
    "skills/convertLocal",
    "skills/deleteLocal",
    "skills/detail",
    "skills/import",
    "skills/installed",
    "skills/list",
    "skills/local/delete",
    "skills/local/list",
    "skills/local/read",
    "skills/local/setEnabled",
    "skills/local/write",
    "skills/remove",
    "skills/setAlias",
    "skills/setEnabled",
    "skills/setLatest",
    "skills/setVersion",
    "skills/updates",
    "skills/versions",
    "subscriptions/list",
    "subscriptions/set",
    "storage/leftovers/clean",
    "storage/leftovers/clean/cancel",
    "storage/sessions/delete",
    "storage/usage/read",
    "vibebot/deliver",
    "vibebot/follow",
    "vibebot/localTools",
    "storage/usage/refresh",
    "telemetry/record",
    "voice/transcribeStart",
    "voice/transcribeStop",
    "voice/transcribeCancel",
    "voice/narrate",
    "voice/narrateCancel",
    "session/turn/enqueue",
    "session/turn/queue/edit/cancel",
    "session/turn/queue/edit/abandon",
    "session/turn/queue/edit/save",
    "session/turn/queue/edit/start",
    "session/turn/queue/read",
    "session/turn/queue/remove",
    "session/turn/queue/replace",
    "session/turn/queue/steer",
    "session/turn/queue/resume",
    "turn/interrupt",
    "turn/retry",
    "turn/start",
    "turn/steer",
    "workspace/git/checkouts",
    "workspace/git/worktrees/auto/update",
    "workspace/git/worktrees/limit/update",
    "workspace/git/worktrees/list",
    "workspace/git/worktrees/prune",
    "workspace/git/worktrees/remove",
    "workspace/prompt/prepare",
    "workspace/trust/decision",
    "workspace/trust/folders/add",
    "workspace/trust/folders/inspect",
    "workspace/trust/folders/list",
    "workspace/trust/folders/update",
    "workspace/trust/untrustedConfig",
    "workspace/trust/status",
)

EXPERIMENTAL_SERVER_METHODS: frozenset[str] = frozenset({
    "session/subagents/interrupt",
    "session/subagents/read",
    "session/subagents/wait",
})
"""Advertised methods whose shapes may still change in a minor release.

A client that calls one should tolerate its removal: the method is then
absent from the ``initialize`` method list, and a call fails as unknown.
"""


class EmptyResponse(ProtocolModel):
    pass


class EventWatermarkResponse(ProtocolModel):
    last_event_id: int = 0


class SessionMCPHttpServer(ProtocolModel):
    transport: Literal["http", "streamable-http"]
    name: str
    url: str
    headers: dict[str, str] = Field(default_factory=dict)


class SessionMCPStdioServer(ProtocolModel):
    transport: Literal["stdio"] = "stdio"
    name: str
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None


type SessionMCPServer = Annotated[
    SessionMCPHttpServer | SessionMCPStdioServer, Field(discriminator="transport")
]


class PageRequest(ProtocolModel):
    cursor: str | None = None
    limit: int = Field(default=200, ge=1, le=500)
    direction: Literal["forward", "backward"] = "backward"


class EventsFilter(ProtocolModel):
    session_ids: list[str] = Field(default_factory=list)
    root_session_ids: list[str] = Field(default_factory=list)
    parent_session_ids: list[str] = Field(default_factory=list)
    event_types: list[str] = Field(default_factory=list)


MAX_EVENTS_READ_BATCH_SIZE = 512


class EventsReadParams(ProtocolModel):
    after_event_id: int | None = Field(default=None, ge=0, strict=True)
    filters: EventsFilter = Field(default_factory=EventsFilter)
    batch_size: int = Field(
        default=100, ge=1, le=MAX_EVENTS_READ_BATCH_SIZE, strict=True
    )


class ReplayEvent(ProtocolModel):
    event_id: int = Field(ge=1, strict=True)
    session_id: str
    method: str
    params: dict[str, JsonValue]


class EventBatch(ProtocolModel):
    type: Literal["events"] = "events"
    events: list[ReplayEvent] = Field(default_factory=list)
    oldest_event_id: int | None = None
    has_more: bool = False


class CompletionConfig(ProtocolModel):
    type: str = "mistral"
    model: str = "mistral-small-latest"


class ToolDefinition(ProtocolModel):
    type: Literal["client_tool"] = "client_tool"
    name: str
    description: str = ""
    input_schema: dict[str, JsonValue] = Field(default_factory=dict)
    output_schema: dict[str, JsonValue] = Field(default_factory=dict)


class HookDefinition(ProtocolModel):
    type: str
    name: str
    matcher: dict[str, JsonValue] = Field(default_factory=dict)


class ExistingWorktreeInput(ProtocolModel):
    kind: Literal["existing"] = "existing"
    cwd: str = Field(min_length=1)


class NewWorktreeInput(ProtocolModel):
    kind: Literal["create"] = "create"
    branch: str = Field(min_length=1)
    name: str = Field(min_length=1)


class AutoWorktreeInput(ProtocolModel):
    kind: Literal["auto"] = "auto"
    prompt: str | None = None


type WorktreeInput = Annotated[
    ExistingWorktreeInput | NewWorktreeInput | AutoWorktreeInput,
    Field(discriminator="kind"),
]


class AgentConfig(ProtocolModel):
    """App-server configuration plus Vibe's runtime launch options."""

    completion: CompletionConfig | None = None
    sandbox: dict[str, JsonValue] | None = None
    instructions: str = ""
    workdir: str | None = None
    tools: list[ToolDefinition] = Field(default_factory=list)
    hooks: list[HookDefinition] = Field(default_factory=list)
    cwd: str | None = None
    workspace_roots: list[str] = Field(default_factory=list)
    # Readable and writable like the cwd, but never opened as projects: their
    # config, skills, hooks and AGENTS.md are not read.
    access_roots: list[str] = Field(default_factory=list)
    worktree: WorktreeInput | None = None
    # The agent; a policy name here is read as ``approval_policy``, as it
    # meant before agents and policies split.
    agent: str | None = None
    approval_policy: str | None = None
    auto_approve: bool = False
    enabled_tools: list[str] | None = None
    disabled_tools: list[str] = Field(default_factory=list)
    max_turns: int | None = None
    max_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_session_tokens: int | None = Field(default=None, ge=0)
    headless: bool = False
    # Off for a session whose turn no one watches, so it is never asked to
    # write the todo plan the client would show in it.
    todo_plan: bool = True
    trust_workspace: bool = False
    mcp_servers: list[SessionMCPServer] = Field(default_factory=list)
    # The terminal the client runs in; `--continue` prefers its last session.
    terminal_key: str | None = Field(default=None, min_length=1)
    # Replaces Vibe's product prompt (or the active agent's own) only: Core's
    # guidance still comes first, and project context and AGENTS.md follow.
    system_prompt: str | None = None

    @field_validator("cwd", "workdir")
    @classmethod
    def _reject_empty_cwd(cls, value: str | None) -> str | None:
        # An empty cwd would silently resolve to the server process cwd,
        # making a directory the caller never named trustable. A client
        # that wants the default omits the field instead.
        if value == "":
            raise ValueError("Session cwd must not be empty")
        return value

    @field_validator("system_prompt")
    @classmethod
    def _reject_blank_system_prompt(cls, value: str | None) -> str | None:
        # A blank one would silently fall back to the product prompt.
        if value is not None and not value.strip():
            raise ValueError("Session system prompt must not be blank")
        return value


SessionOptions = AgentConfig


def _hyphenated_uuid(value: str) -> str | None:
    """``value`` lowercased when it is a UUID in its hyphenated form."""
    lower = value.lower()
    try:
        return lower if str(UUID(lower)) == lower else None
    except ValueError:
        return None


class SessionOpenParams(ProtocolModel):
    agent_config: AgentConfig = Field(default_factory=AgentConfig)
    history_limit: int = Field(default=200, ge=1, le=500)

    @property
    def cwd(self) -> str | None:
        return self.agent_config.cwd or self.agent_config.workdir


class SessionKind(StrEnum):
    """Lifecycle role of a session as seen by the server.

    ``NORMAL`` — a genuine user-initiated session; emits new-session telemetry
    and is persisted to disk as soon as a turn runs.

    ``EPHEMERAL`` — a throwaway session used to warm up the runtime while the
    in-app picker is shown; it is discarded on resume and must not emit
    new-session telemetry or be counted as a new session.
    """

    NORMAL = auto()
    EPHEMERAL = auto()


class SessionStartTurn(ProtocolModel):
    message: list[ContentBlock] = Field(min_length=1)
    client_user_message_id: str | None = None


class SessionProjectStamp(ProtocolModel):
    kind: Literal["local", "cloud"]
    id: str = Field(min_length=1)


class SessionNoProject(ProtocolModel):
    kind: Literal["none"] = "none"


type SessionStartProject = Annotated[
    SessionProjectStamp | SessionNoProject, Field(discriminator="kind")
]


class SessionStartParams(SessionOpenParams):
    idempotency_key: str | None = None
    # Written to the session metadata; forks and replacements inherit their source's.
    # Absent, as from the CLI and vibe-acp, stamps the local project whose folder
    # holds the cwd, or leaves the session unstamped. "none" without a cwd runs the
    # session in a new scratch folder.
    project: SessionStartProject | None = None
    kind: SessionKind = SessionKind.NORMAL
    # Applied before the first turn, as the matching mid-session changes are.
    title: str | None = Field(default=None, min_length=1)
    model: str | None = None
    reasoning_effort: str | None = None
    # As on `config/model/write`: otherwise the model and level also become
    # the user's default.
    session_only: bool = False
    first_turn: SessionStartTurn | None = None
    # The session that started this one to hand it first_turn; saved with the
    # session and listed by `session/list`. A session attached to its starter
    # cannot start sessions itself; a detached one is started without it.
    started_by_session_id: str | None = None
    # The session whose `session/spawn` asked for this start, attached or
    # detached: the session then runs that session's approval policy as it is
    # now, read live or from its saved pin, and a start asking for another
    # one, or for auto-approve, is refused.
    spawned_by_session_id: str | None = Field(default=None, min_length=1)
    # How many session messages and starts led to first_turn since a user
    # wrote; see `SessionPeerSendParams.hops`.
    hops: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    # The new session's ID, a hyphenated UUID the caller picks to resume it by
    # later, in any case; kept lowercase. A start under the ID of a saved session,
    # or of one open anywhere, is refused. Absent, the server mints one.
    session_id: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("session_id")
    @classmethod
    def _canonical_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (canonical := _hyphenated_uuid(value)) is None:
            raise ValueError("sessionId must be a hyphenated UUID")
        return canonical

    @model_validator(mode="after")
    def _projectless_takes_no_worktree(self) -> Self:
        if (
            isinstance(self.project, SessionNoProject)
            and self.agent_config.worktree is not None
        ):
            raise ValueError("a session without a project takes no worktree")
        return self


def _is_none(value: object) -> bool:
    return value is None


def _require_non_blank_str(value: str) -> str:
    if not value.strip():
        raise ValueError("runtimeGeneration must not be empty")
    return value


RuntimeGeneration = Annotated[StrictStr, AfterValidator(_require_non_blank_str)]
OptionalRuntimeGeneration = Annotated[
    RuntimeGeneration | None, Field(exclude_if=_is_none)
]


class SessionStartResponse(EventWatermarkResponse):
    state: PublicSessionState
    runtime_generation: OptionalRuntimeGeneration = None


class SessionReadParams(ProtocolModel):
    session_id: str
    history: PageRequest | None = Field(default_factory=PageRequest)
    turns: PageRequest | None = Field(default_factory=PageRequest)

    @property
    def include_history(self) -> bool:
        return self.history is not None

    @property
    def include_turns(self) -> bool:
        return self.turns is not None

    @property
    def history_limit(self) -> int:
        return self.history.limit if self.history is not None else 1

    @property
    def turns_limit(self) -> int:
        return self.turns.limit if self.turns is not None else 1


class SessionHolderClient(ProtocolModel):
    """The client of the connection holding a session on the shared app
    server, as ``held_by_another_connection`` names it; each field None when
    unknown.
    """

    client_pid: int | None = None
    executable: str | None = None
    terminal: str | None = None


class SessionLeaseHolder(ProtocolModel):
    process_id: int | None = None
    client: SessionHolderClient | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    """Set only by the shared app server, only for a session another of its
    connections holds: that connection's client.
    """


class SessionReadResponse(EventWatermarkResponse):
    state: PublicSessionState
    runtime_generation: OptionalRuntimeGeneration = None


class SessionLeaseUpdate(ProtocolModel):
    session_id: str
    lease_holder: SessionLeaseHolder | None = None


class SessionLeaseSubscribeResponse(ProtocolModel):
    held: list[SessionLeaseUpdate]


class SessionLeaseEnded(ProtocolModel):
    pass


class SessionResumeParams(SessionOpenParams):
    session_id: str
    interrupt_left_turn: bool = False
    """End the turn a stopped process left running in the session, and in its
    subagents, as interrupted, instead of carrying it on: nothing is sent, run
    or asked again."""
    interrupt_unrecoverable_left_turn: bool = False
    """As ``interrupt_left_turn``, only when a turn left in the session's tree
    was already recovered too often, decided as the session opens; otherwise
    the left turn is carried on. A session already open in the process is
    judged by the left turn it holds for its owner; one it already carries on
    is left running. ``interrupt_left_turn`` wins when both are set."""
    viewing: bool = False
    """The client opens the session to show it. Unless the client asks more of
    it than reads, the server releases it once no client has viewed it for a
    while (see ``session/view`` and ``session/released``)."""

    @field_validator("session_id")
    @classmethod
    def _lowercase_uuid(cls, value: str) -> str:
        # Session IDs are stored lowercase: a launcher may spell its UUID in
        # capitals, as `session/start` accepts it.
        return _hyphenated_uuid(value) or value


class SessionViewParams(ProtocolModel):
    session_id: str
    viewing: bool
    """Whether the client still shows the session."""


class SessionReleasedParams(ProtocolModel):
    """The server found the session unused: the client closes the channel,
    which saves it and frees its lease, and opens it again when it needs it.
    """

    session_id: str
    reason: Literal["not_viewed", "idle"]
    last_request_id: int | str | None
    """The last request the server had received on the channel: a client that
    sent one since keeps the session."""


class SessionResumeResponse(EventWatermarkResponse):
    state: PublicSessionState
    runtime_generation: OptionalRuntimeGeneration = None


class SessionContinueParams(SessionOpenParams):
    """Vibe extension that resumes the latest eligible session."""


class SessionContinueResponse(EventWatermarkResponse):
    state: PublicSessionState
    runtime_generation: OptionalRuntimeGeneration = None


class SessionForkParams(ProtocolModel):
    idempotency_key: str | None = None
    source_session_id: str
    entry_id: str | None = None
    agent_config: AgentConfig | None = None
    after_turn_id: str | None = None
    history_limit: int = Field(default=200, ge=1, le=500)
    attach: bool = True


class SessionForkResponse(EventWatermarkResponse):
    source_session_id: str
    state: PublicSessionState
    runtime_generation: OptionalRuntimeGeneration = None


class SessionStopParams(ProtocolModel):
    session_id: str
    # headless_run_finished confirms a successful CLI outcome for process handoff.
    # Only other (deletion) changes the session_end hook's reason from exit.
    reason: str | None = None


class SessionStopResponse(ProtocolModel):
    closed: bool = True


class SessionClientLossUpdateParams(ProtocolModel):
    """The connection's keep-running switch, for the shared server: whether
    the session it holds runs on with no client, as a background session, if
    the connection ends without ``session/stop`` (a quit, a crash, a closed
    terminal), or stops as ``session/stop`` would (the default). It stays set
    when the connection opens another session. Other app servers ignore it.
    """

    session_id: str
    keep_running: StrictBool


SERVER_CLOSING: Final = "server/closing"


class ServerClosingParams(ProtocolModel):
    """``server/closing``: the shared server drains. Sent once to each
    connected client after it stops taking connections and before it ends
    the client's connection, so the end of stream that follows is the
    server's stop, not a crash. Best effort: a connection whose notifications
    are withheld does not get it.

    ``reason``: why it stops. A client sees ``stop`` (hello ``stop``, as
    ``vibe stop`` sends) or ``signal`` (SIGTERM) today; values may be added,
    and a client shows one it does not know as a stop of the server.
    """

    reason: str


class SessionSubagentsWaitParams(ProtocolModel):
    """Experimental: wait until no subagent of the session has a turn running.

    Starts no turn of the session's own: a subagent's late result stays
    queued for it.
    """

    session_id: str
    timeout_ms: int = Field(ge=0, le=86_400_000)


class SubagentRef(ProtocolModel):
    session_id: str
    name: str
    agent_type: str | None = None


class SessionSubagentsWaitResponse(ProtocolModel):
    """``settled`` is false when the timeout ran out first; ``running`` lists
    the subagents still running then.
    """

    settled: bool
    running: list[SubagentRef] = Field(default_factory=list)


class SessionSubagentsInterruptParams(ProtocolModel):
    """Experimental: interrupt every running subagent of the session.

    ``reason`` becomes the interrupted turn's reason. Does not wait for the
    subagents to settle; ``session/subagents/wait`` does.
    """

    session_id: str
    reason: str = Field(min_length=1)


class SubagentInterruptOutcome(StrEnum):
    INTERRUPTED = "interrupted"
    NOT_RUNNING = "notRunning"
    FAILED = "failed"


class SubagentInterruptResult(ProtocolModel):
    """One subagent that was running. ``notRunning``: it ended on its own
    first. ``failed``: the interrupt raised ``error``, and the subagent may
    still be running.
    """

    session_id: str
    name: str
    outcome: SubagentInterruptOutcome
    error: str | None = None


class SessionSubagentsInterruptResponse(ProtocolModel):
    results: list[SubagentInterruptResult] = Field(default_factory=list)


class LeftTurnsReadParams(ProtocolModel):
    """The turns this connection's owner left mid-flight in an earlier process
    that this process is carrying on (``initialize.capabilities.resumeLeftTurns``).
    """


class LeftTurnEntry(ProtocolModel):
    session_id: str
    # ``waiting_for_lender``: no process-lifetime channel
    # (``platformCredentials.lifetime: "process"``) lends its account a
    # sign-in yet; ``queued``: waiting for its resume; ``resuming``: reopened;
    # ``running``: carried on with no client attached; ``failed``: its resume
    # failed or timed out before its turn ran, so the turn is left as it was;
    # ``running_elsewhere``: another live app-server process holds it open.
    state: Literal[
        "waiting_for_lender",
        "queued",
        "resuming",
        "running",
        "failed",
        "running_elsewhere",
    ]


# ``not_resuming``: nothing resumes the owner's left turns in this process (it
# never opted in, or the server resumes none); ``no_account``: the connection sent no ``account``;
# ``listing``: more may follow; ``listing_failed``: the owner's next
# ``initialize`` with ``resumeLeftTurns`` lists again; ``listing_timed_out``:
# the stop gave up waiting for the listing; ``needs_process_lender``: this
# connection asked for ``resumeLeftTurns`` but lends its sign-in only while it
# is open (``platformCredentials.lifetime``), so nothing was resumed;
# ``resumed_elsewhere``: another app-server process on the same store resumes
# the owner's left turns, and this one resumes none until that one exits.
LeftTurnsStatus = Literal[
    "not_resuming",
    "needs_process_lender",
    "no_account",
    "listing",
    "listed",
    "listing_failed",
    "listing_timed_out",
    "resumed_elsewhere",
]


class LeftTurnsReadResponse(ProtocolModel):
    status: LeftTurnsStatus
    turns: list[LeftTurnEntry] = Field(default_factory=list)


class LeftTurnsInterruptParams(ProtocolModel):
    """End every turn of this connection's owner the process is carrying on:
    a queued one as interrupted without running it, a running one by
    interrupting it. A session a client has attached since is not touched, nor
    one another app-server process runs.
    """


class StoppedLeftTurnEntry(ProtocolModel):
    session_id: str
    # ``interrupted``: it was running and is now interrupted;
    # ``ended_before_running``: it never ran, and is now interrupted;
    # ``still_running``: the interrupt did not end it, and it stays listed;
    # ``taken_by_client``: a client attached to it since, so it is left alone;
    # ``already_ended``: its turn ended before the stop;
    # ``failed``: it could not be resumed or interrupted;
    # ``running_elsewhere``: another app-server process runs it, or, on the
    # shared app server, another connection holds it, so this one left it
    # alone. A multiplexed process also asks that process to stop it; the
    # shared app server does not, so it keeps running there.
    outcome: Literal[
        "interrupted",
        "ended_before_running",
        "still_running",
        "taken_by_client",
        "already_ended",
        "failed",
        "running_elsewhere",
    ]


class LeftTurnsInterruptResponse(ProtocolModel):
    status: LeftTurnsStatus
    turns: list[StoppedLeftTurnEntry] = Field(default_factory=list)


class CutSessionsReadParams(ProtocolModel):
    """Interrupted sessions in the configured user store. Never resumes them."""


class CutSession(ProtocolModel):
    session_id: str
    title: str | None
    cwd: str
    kind: str
    at: int


class CutSessionsReadResponse(ProtocolModel):
    sessions: list[CutSession] = Field(default_factory=list)


class TurnsInFlightReadParams(ProtocolModel):
    """Every root session of this connection's owner whose turn an app-server
    process sharing the store runs or will run: held by a client, or carried
    on by the server.
    """


# ``running``: its turn runs; ``waiting_for_user``: its turn waits on a
# question or an approval; ``subagent_running``: its own turn ended but a
# subagent still runs. A turn the server carries on takes its left-turn state.
TurnInFlightState = Literal[
    "running",
    "waiting_for_user",
    "subagent_running",
    "waiting_for_lender",
    "queued",
    "resuming",
]


class TurnInFlightEntry(ProtocolModel):
    session_id: str
    # The session's title, else its preview; None when it has neither.
    title: str | None
    # ``client``: a client holds the session open; ``server``: the server
    # carries it on with no client (``session/leftTurns/read``).
    holder: Literal["client", "server"]
    state: TurnInFlightState


class UnansweredProcess(ProtocolModel):
    """Another process of the owner that did not answer: its turns may run."""

    process_id: int
    reason: Literal["timed_out", "unreachable", "failed"]


class TurnsInFlightReadResponse(ProtocolModel):
    # As ``session/leftTurns/read`` answers it, from the process that resumes
    # the owner's left turns.
    status: LeftTurnsStatus
    sessions: list[TurnInFlightEntry] = Field(default_factory=list)
    unanswered: list[UnansweredProcess] = Field(default_factory=list)


class TurnsInFlightInterruptParams(ProtocolModel):
    """End every turn ``session/turnsInFlight/read`` lists: a held session's
    turn and its subagents', and the left turns the server carries on.
    """


class StoppedTurnInFlightEntry(ProtocolModel):
    session_id: str
    holder: Literal["client", "server"]
    # As ``session/leftTurns/interrupt`` answers it; a held session's turn is
    # ``interrupted``, ``already_ended``, ``still_running`` or ``failed``.
    # ``running_elsewhere``: only from the shared app server, for a turn
    # another connection or another app-server process holds, which it leaves
    # to that holder.
    outcome: Literal[
        "interrupted",
        "ended_before_running",
        "still_running",
        "taken_by_client",
        "already_ended",
        "failed",
        "running_elsewhere",
    ]


class TurnsInFlightInterruptResponse(ProtocolModel):
    status: LeftTurnsStatus
    sessions: list[StoppedTurnInFlightEntry] = Field(default_factory=list)
    unanswered: list[UnansweredProcess] = Field(default_factory=list)


type PendingCallbackStatus = Literal["open", "settled"]


class PendingCallbacksReadParams(ProtocolModel):
    """Open or recently settled approvals and questions of the owner's root
    sessions (``status``: ``open`` across this process and its multiplexed
    peers, or ``settled`` paginated newest first from the shared Vibe home).
    """

    status: PendingCallbackStatus = "open"
    cursor: str | None = None
    limit: int | None = Field(default=None, ge=1, le=100)


class PendingCallbackEntry(ProtocolModel):
    session_id: str
    # The session's title, else its preview; None when it has neither.
    title: str | None
    cwd: str | None
    project: PublicSessionProject | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # As ``callback/call`` delivers it: its choices or questions included.
    callback: PublicCallbackEntry
    opened_at: int
    closed_at: int | None = Field(default=None, exclude_if=lambda value: value is None)


class PendingCallbacksReadResponse(ProtocolModel):
    # Oldest opened_at first when status == "open"; newest closed_at first when "settled".
    entries: list[PendingCallbackEntry] = Field(default_factory=list)
    next_cursor: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    unanswered: list[UnansweredProcess] = Field(default_factory=list)


SESSION_STATES_CHANGED_METHOD: Final = "session/states/changed"


class SessionStatesChangedParams(ProtocolModel):
    """Sent to a client that declared ``sessionStates``: the status or the
    open callbacks of one of its owner's root sessions changed, in this
    process or another multiplexed one. ``session_id`` names the root session
    whose state changed; the client reads again what it shows of it.
    ``settledChanged`` is set when its settled callbacks changed, the history
    ``session/pendingCallbacks/read`` lists with ``status="settled"``: an ask
    was filed, or the session was archived or deleted.
    """

    session_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    settled_changed: bool = Field(
        default=False, exclude_if=lambda value: value is False
    )


class SessionStatesSubscribeParams(ProtocolModel):
    """Toggle ``session/states/changed`` notifications on an initialized channel."""

    enabled: bool = True


class PendingCallbackAnswerParams(ProtocolModel):
    """Answer a callback ``session/pendingCallbacks/read`` lists, as
    ``callback/result`` answers it.
    """

    session_id: str
    callback_id: str
    kind: Literal["approval", "user_input"]
    output: CallbackOutput


# ``not_open``: answered elsewhere, or its turn ended. ``not_listed``: the
# list leaves it out. ``session_not_here``: no session of the owner this
# process holds; ask the process that runs it.
type PendingCallbackRefusal = Literal[
    "not_open", "not_listed", "kind_mismatch", "invalid_output", "session_not_here"
]


class PendingCallbackAnswerResponse(ProtocolModel):
    answered: bool
    reason: PendingCallbackRefusal | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SessionSubagentsReadParams(ProtocolModel):
    """Experimental: what each subagent of the session did, in spawn order.

    Each store read is given up when ``timeoutMs`` runs out: the subagent is
    still listed, without the fields that read would have filled.
    """

    session_id: str
    timeout_ms: int = Field(default=5_000, ge=0, le=600_000)


class SubagentRunStatus(StrEnum):
    RUNNING = "running"
    IDLE = "idle"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    CLOSED = "closed"
    UNKNOWN = "unknown"


class SubagentUsage(ProtocolModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    total_tokens: int = 0


class SubagentRun(ProtocolModel):
    """One subagent of the session.

    ``spawnCallId`` is the model's tool call that spawned it. ``sessionDir``
    is its store, when one is on disk. ``model`` is the provider model its
    agent called, absent unless this process saw it call exactly one.
    ``usage`` and ``costUsd`` are absent when its store could not be read in
    time or is gone. ``costUsd`` is priced at the rates of ``pricingModel``,
    a configured model's alias: the subagent's own model, or the root's when
    that is unknown, and ``pricingFallback`` is then true. ``steps`` counts
    its agent model calls this process saw, absent when none.
    """

    session_id: str
    parent_session_id: str
    root_session_id: str
    name: str
    agent_type: str | None = None
    spawn_action_id: str
    spawn_call_id: str | None = None
    status: SubagentRunStatus
    session_dir: str | None = None
    model: str | None = None
    usage: SubagentUsage | None = None
    cost_usd: float | None = None
    pricing_model: str | None = None
    pricing_fallback: bool = False
    steps: int | None = None


class SessionSubagentsReadResponse(ProtocolModel):
    subagents: list[SubagentRun] = Field(default_factory=list)


class SessionListParams(ProtocolModel):
    cursor: str | None = None
    limit: int = Field(default=50, ge=1, le=500)
    root_session_id: str | None = None
    parent_session_id: str | None = None
    cwd: str | None = None
    # Union of `cwd` matching over several checkouts.
    cwds: list[str] | None = None
    # ``True`` keeps only pinned sessions, ``False`` only unpinned ones, and
    # ``None`` asks for both.
    pinned: bool | None = None
    include_archived: bool = False
    # Only the sessions that owe another session a reply, which a client
    # resumes when it starts so the reply goes out.
    owes_reply: bool = Field(default=False, exclude_if=lambda value: not value)
    # Only the given sessions, read without the others; and extras for the
    # page's sessions when asked for.
    session_ids: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    include: list[SessionListInclude] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    # Only the root sessions an app server that stopped or died left with a
    # turn running: a client resumes them so the turn carries on.
    interrupted: bool = Field(default=False, exclude_if=lambda value: not value)
    # Only the sessions whose project, as listed (a stamp, else the local
    # project whose folder holds them), is one of these.
    projects: list[PublicSessionProject] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Only the sessions no local project claims: in none, unstamped outside
    # every project's folders, or stamped with a project gone from this
    # machine or a cloud backing another account made.
    projectless: bool = Field(default=False, exclude_if=lambda value: not value)
    # The signed-in account, for ``projectless``: a cloud backing another
    # account made claims no session. None lets every backing claim.
    account: LocalProjectCloudOwner | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Only the sessions that run in a folder.
    has_cwd: bool = Field(default=False, exclude_if=lambda value: not value)
    # ``True`` keeps only the sessions the user has not seen.
    unseen: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    # Leaves these sessions out, for a client that lists them from its own
    # live copies instead.
    exclude_session_ids: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Only the sessions one of these sessions started.
    started_by: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Only the sessions whose folder is one of these or inside one, both
    # compared with links resolved.
    using_folders: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    order: SessionListOrder = Field(
        default="updated", exclude_if=lambda value: value == "updated"
    )
    # Only the root sessions with scheduled loops that no process holds open,
    # stamped with the listing connection's owner: the server reopens them
    # after a restart so their loops go on.
    scheduled_loops: bool = Field(default=False, exclude_if=lambda value: not value)
    include_started_sessions: bool = Field(
        default=False, exclude_if=lambda value: not value
    )


# Newest first by: ``updated`` the last change; ``bumped`` the last user turn,
# then creation; ``pinned`` the pin, unpinned sessions last.
type SessionListOrder = Literal["updated", "bumped", "pinned"]
# ``data.reason`` of the ``invalid_params`` error a ``session/list`` cursor gets
# when it walks another order, or cannot be read.
type SessionListCursorRefusal = Literal["cursor_mismatch", "cursor_invalid"]
SESSION_LIST_CURSOR_MISMATCH: Final[SessionListCursorRefusal] = "cursor_mismatch"
SESSION_LIST_CURSOR_INVALID: Final[SessionListCursorRefusal] = "cursor_invalid"
# ``total``: how many sessions match the request, over every page.
type SessionListInclude = Literal["pullRequests", "total"]


class SessionListResponse(ProtocolModel):
    items: list[PublicSession] = Field(default_factory=list)
    next_cursor: str | None = None
    previous_cursor: str | None = None
    # By session id, for the page's sessions, only when asked for with
    # `include`; left out of every other answer.
    pull_requests: dict[str, list[PublicSessionArtifact]] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Only when asked for with `include`.
    total: int | None = Field(default=None, exclude_if=lambda value: value is None)
    # For each session `exclude_session_ids` left out that the listing holds,
    # its listed project, so a client places its own copy as the listing would.
    # Also a supported lookup of many sessions' projects in one request: the
    # client leaves them all out and reads this, whatever the page holds.
    excluded_session_projects: dict[str, PublicSessionProject | None] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def data(self) -> list[PublicSession]:
        return self.items


class SessionDeleteParams(ProtocolModel):
    session_id: str


class SessionArchiveParams(ProtocolModel):
    session_id: str
    archived: bool
    # Refuse, as a conflict with `data.refusal` "busy", a session that is
    # working (a turn running or queued, or work a turn started), checked in one
    # step with the archive.
    require_idle: bool = Field(default=False, exclude_if=lambda value: not value)
    # Archiving also archives the sessions this one started, down the chain,
    # as `SessionArchiveResponse.started_sessions` reports. Ignored when
    # unarchiving.
    include_started_sessions: bool = Field(
        default=False, exclude_if=lambda value: not value
    )


# `data.refusal` of a `conflict` the server decided over another session's
# request: an archive requiring idle, or a message another session sent.
type PeerRefusal = Literal["archived", "busy", "paused"]
PEER_REFUSAL_ARCHIVED: Final = "archived"
PEER_REFUSAL_BUSY: Final = "busy"
PEER_REFUSAL_PAUSED: Final = "paused"

# `details.reason` of a `start_session` or `send_to_session` tool error a
# session limit refused.
# `reply_pending`: the sending turn owes the target its final message, which
# reaches it on its own once the turn ends.
type SessionLimitRefusal = Literal[
    "session_depth", "started_sessions", "session_hops", "reply_pending"
]
SESSION_LIMIT_DEPTH: Final = "session_depth"
SESSION_LIMIT_STARTED_SESSIONS: Final = "started_sessions"
SESSION_LIMIT_HOPS: Final = "session_hops"
SESSION_LIMIT_REPLY_PENDING: Final = "reply_pending"

# `details.reason` of a session tool error. `not_delivered_in_time`: something
# a send needed could not be reached in time, so nothing was sent.
# `session_busy`: another app-server process holds the session and could not
# be asked; `details.process_id` names it when known. `session_archived` and
# `session_not_found`: the target is archived, or no session has that id.
type PeerToolRefusal = Literal[
    "not_delivered_in_time", "session_busy", "session_archived", "session_not_found"
]
PEER_SEND_NOT_DELIVERED_IN_TIME: Final = "not_delivered_in_time"
PEER_SESSION_BUSY: Final = "session_busy"
PEER_SESSION_ARCHIVED: Final = "session_archived"
PEER_SESSION_NOT_FOUND: Final = "session_not_found"

# Whether a message another session sends may start a turn on an idle session.
type PeerDelivery = Literal["queue", "start_turn"]
# Spelled out here rather than imported from vibe.core.types: the protocol is
# the wire contract and must not pull core into the app-server clients.
type ReplyOutcome = Literal["completed", "failed", "interrupted"]


# Why archiving a session left one it started unarchived, with the sessions
# that one started in turn: it is working, pinned, in another project, or its
# archive failed.
type StartedSessionSkipReason = Literal["busy", "pinned", "other_project", "failed"]


class StartedSessionSkipped(ProtocolModel):
    session_id: str
    reason: StartedSessionSkipReason


class StartedSessionsArchived(ProtocolModel):
    archived: list[str] = Field(default_factory=list)
    skipped: list[StartedSessionSkipped] = Field(default_factory=list)


class SessionArchiveResponse(ProtocolModel):
    archived_at: int | None = None
    # Only when archiving with `include_started_sessions`.
    started_sessions: StartedSessionsArchived | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SessionTitleUpdateParams(ProtocolModel):
    session_id: str
    title: str


class SessionTitleUpdateResponse(ProtocolModel):
    title: str
    updated_at: str | None = None
    last_event_id: int | None = None


class SessionPinParams(ProtocolModel):
    session_id: str
    pinned: bool


class SessionPinResponse(ProtocolModel):
    # Absent while the session is unpinned, so the response says both whether
    # the session is pinned and, when it is, how it should sort against the
    # rest of the shelf.
    pinned_at: int | None = None


class SessionMarkAsSeenParams(ProtocolModel):
    session_id: str


class SessionMarkAsUnseenParams(ProtocolModel):
    session_id: str


class SessionHistoryListParams(ProtocolModel):
    session_id: str
    turn_id: str | None = None
    page: PageRequest = Field(default_factory=PageRequest)

    @property
    def cursor(self) -> str | None:
        return self.page.cursor

    @property
    def limit(self) -> int:
        return self.page.limit

    @property
    def sort_direction(self) -> Literal["forward", "backward"]:
        return self.page.direction


class SessionHistoryListResponse(ProtocolModel):
    items: list[PublicHistoryEntry] = Field(default_factory=list)
    next_cursor: str | None = None
    previous_cursor: str | None = None

    @property
    def data(self) -> list[PublicHistoryEntry]:
        return self.items

    @property
    def backwards_cursor(self) -> str | None:
        return self.previous_cursor


class SessionHistoryGetParams(ProtocolModel):
    session_id: str
    history_limit: int = Field(default=200, ge=1, le=500)


class SessionHistoryGetResponse(ProtocolModel):
    history: list[PublicHistoryEntry]


class SessionTurnsListParams(ProtocolModel):
    session_id: str
    page: PageRequest = Field(default_factory=PageRequest)

    @property
    def cursor(self) -> str | None:
        return self.page.cursor

    @property
    def limit(self) -> int:
        return self.page.limit

    @property
    def sort_direction(self) -> Literal["forward", "backward"]:
        return self.page.direction


class SessionTurnsListResponse(ProtocolModel):
    items: list[PublicTurn] = Field(default_factory=list)
    next_cursor: str | None = None
    previous_cursor: str | None = None

    @property
    def data(self) -> list[PublicTurn]:
        return self.items

    @property
    def backwards_cursor(self) -> str | None:
        return self.previous_cursor


class SessionShellCommandParams(ProtocolModel):
    session_id: str
    command: str | None = None
    cwd: str | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=600)
    operation_id: str | None = None
    action: Literal["run", "interrupt"] = "run"

    @model_validator(mode="after")
    def validate_action(self) -> SessionShellCommandParams:
        if self.action == "run" and (self.command is None or not self.command.strip()):
            raise ValueError("command is required for action='run'")
        if self.action == "interrupt" and self.operation_id is None:
            raise ValueError("operation_id is required for action='interrupt'")
        return self


class SessionShellCommandResponse(ProtocolModel):
    accepted: Literal[True] = True
    last_event_id: int
    context_injected: bool = True


class ImportJobStartParams(ProtocolModel):
    harnesses: list[ImportHarness] = Field(min_length=1)

    @field_validator("harnesses")
    @classmethod
    def validate_unique_harnesses(
        cls, harnesses: list[ImportHarness]
    ) -> list[ImportHarness]:
        if len(harnesses) != len(set(harnesses)):
            raise ValueError("harnesses must not contain duplicates")
        return harnesses


class ImportDiscoveryParams(ProtocolModel):
    pass


class ImportDiscoveryResponse(ProtocolModel):
    harnesses: list[ImportHarnessDiscovery]


class ImportJobStartResponse(ProtocolModel):
    job: ImportJob


class ImportJobReadParams(ProtocolModel):
    after_event_id: int = Field(default=0, ge=0, strict=True)
    wait_ms: int = Field(default=0, ge=0, le=5_000, strict=True)


class ImportJobReadResponse(ProtocolModel):
    event_id: int = Field(ge=0, strict=True)
    job: ImportJob | None


class ImportJobUpdatedParams(ProtocolModel):
    event_id: int = Field(ge=0, strict=True)
    job: ImportJob | None


# Storage usage: how much of the disk Vibe uses, per session. Every field a
# client reads has a default, so an older or newer server still parses.
type StorageUsageStatus = Literal["up_to_date", "refreshing", "partial", "failed"]
type StorageSizeKind = Literal["private", "allocated"]
type StorageOtherKind = Literal[
    "worktree_template",
    "worktree_trash",
    "worktrees_unknown",
    "shared_scratchpad",
    "orphan_history",
    "logs_and_caches",
]
type StorageUsageRefreshReason = Literal[
    "fresh", "already_running", "running_elsewhere"
]
STORAGE_USAGE_UPDATED: Final = "storage/usage/updated"
STORAGE_LEFTOVERS_CLEAN_PROGRESS: Final = "storage/leftovers/clean/progress"


class StorageUsageReadParams(ProtocolModel):
    pass


class StorageDiskSpace(ProtocolModel):
    total_bytes: int = 0
    free_bytes: int = 0
    # Free space below it is low: the lower of 10% of the disk and 20 GB.
    low_threshold_bytes: int = 0
    is_low: bool = False
    read_at: int = 0


class StorageUsageTotals(ProtocolModel):
    active_sessions_bytes: int = 0
    archived_sessions_bytes: int = 0
    leftover_worktrees_bytes: int = 0
    other_vibe_data_bytes: int = 0
    # Each worktree once; worktrees not measured yet are left out.
    total_bytes: int = 0


class StorageSessionUsage(ProtocolModel):
    session_id: str
    title: str | None = None
    cwd: str | None = None
    archived: bool = False
    # A process holds the session's lease, checked at read time.
    open: bool = False
    last_activity_at: int = 0
    # Subagent children included.
    history_bytes: int = 0
    # The worktree the session works in, when it claims several: the one its
    # folder is in, else the first.
    worktree_id: str | None = None
    # Every worktree the session claims, ``worktree_id`` first. Empty from a
    # server before this field: ``worktree_id`` alone then.
    worktree_ids: list[str] = Field(default_factory=list)
    # The session's own history folder, absolute; its subagent children's
    # folders are counted in ``history_bytes`` but live beside it. None from a
    # server before this field. Local clients only, never telemetry.
    history_path: str | None = None
    # What ``storage/sessions/delete`` of this session alone frees, set at
    # read time from the snapshot: its history, and each worktree no other
    # session claims. None: unknown, from a server or a cache before it.
    delete_bytes: int | None = None
    # One of those worktrees is not measured yet: ``delete_bytes`` is a
    # lower bound.
    delete_bytes_at_least: bool = False


class StorageWorktreeUsage(ProtocolModel):
    # "<bucket>/<name>"
    id: str
    path: str
    branch: str | None = None
    repo_name: str | None = None
    # None: not measured yet.
    bytes: int | None = None
    measured_at: int | None = None
    session_ids: list[str] = Field(default_factory=list)
    leftover: bool = False
    # False: a folder with no claim.
    managed: bool = True
    is_copy_on_write: bool = False


class StorageOtherUsage(ProtocolModel):
    kind: StorageOtherKind
    path: str
    bytes: int = 0


class StorageSessionSuggestion(ProtocolModel):
    inactive_days: int = 30
    session_ids: list[str] = Field(default_factory=list)
    # Unmeasured worktrees count for nothing in it.
    reclaimable_bytes: int = 0
    # A worktree the action would free is not measured yet:
    # ``reclaimable_bytes`` is a lower bound.
    reclaimable_at_least: bool = False


class StorageLeftoverFolder(ProtocolModel):
    # "<bucket>/<name>", as a worktree id.
    id: str
    path: str
    bytes: int = 0


class StorageLeftoverCleanup(ProtocolModel):
    """What ``storage/leftovers/clean`` would remove: worktrees no session
    claims (managed or unmanaged linked worktrees in Vibe's buckets), broken
    managed checkouts (deleted without a Git snapshot, offered unselected and
    left out of ``reclaimable_bytes``), and folders of a worktree bucket with
    no claim and no ``.git``. The server checks each again when asked to remove
    it.
    """

    worktree_ids: list[str] = Field(default_factory=list)
    broken_worktree_ids: list[str] = Field(default_factory=list)
    unknown_folders: list[StorageLeftoverFolder] = Field(default_factory=list)
    # The measured healthy worktrees' sizes and the unknown folders' sizes.
    reclaimable_bytes: int = 0


class StorageUsageSnapshot(ProtocolModel):
    scan_started_at: int
    measured_at: int
    duration_ms: int = 0
    # Every worktree was re-measured.
    full: bool = False
    size_kind: StorageSizeKind = "allocated"
    skipped_entry_count: int = 0
    not_measured_count: int = 0
    totals: StorageUsageTotals = Field(default_factory=StorageUsageTotals)
    sessions: list[StorageSessionUsage] = Field(default_factory=list)
    worktrees: list[StorageWorktreeUsage] = Field(default_factory=list)
    other: list[StorageOtherUsage] = Field(default_factory=list)
    archive_suggestion: StorageSessionSuggestion = Field(
        default_factory=StorageSessionSuggestion
    )
    # Archived sessions idle as long, and what deleting them frees: their
    # histories and each worktree no other session would still use.
    delete_suggestion: StorageSessionSuggestion = Field(
        default_factory=StorageSessionSuggestion
    )
    leftover_cleanup: StorageLeftoverCleanup = Field(
        default_factory=StorageLeftoverCleanup
    )


class StorageUsageReadResponse(ProtocolModel):
    status: StorageUsageStatus = "up_to_date"
    # None before the first scan.
    snapshot: StorageUsageSnapshot | None = None
    disk: StorageDiskSpace = Field(default_factory=StorageDiskSpace)
    # An archive, delete or worktree removal happened after the scan started.
    stale: bool = False


class StorageLeftoversCleanParams(ProtocolModel):
    # Client-chosen id echoed on ``storage/leftovers/clean/progress`` and
    # required by ``storage/leftovers/clean/cancel``.
    operation_id: str = Field(min_length=1)
    worktree_ids: list[str] = Field(default_factory=list)
    broken_worktree_ids: list[str] = Field(default_factory=list)
    folder_ids: list[str] = Field(default_factory=list)


type StorageLeftoverKeptReason = Literal[
    "claimed", "in_use", "kept_dirty", "not_found", "unsafe", "error"
]


class StorageLeftoverKept(ProtocolModel):
    id: str
    reason: StorageLeftoverKeptReason


class StorageLeftoversCleanResponse(ProtocolModel):
    removed: list[str] = Field(default_factory=list)
    kept: list[StorageLeftoverKept] = Field(default_factory=list)
    # True when ``storage/leftovers/clean/cancel`` stopped the run early;
    # items already removed stay in ``removed``.
    cancelled: bool = False


type StorageCleanupPhase = Literal["checking", "removing", "finishing"]


class StorageLeftoversCleanProgressParams(ProtocolModel):
    operation_id: str
    phase: StorageCleanupPhase
    # 1-based position of the item currently being processed (0 during
    # ``finishing``).
    item_index: int = 0
    item_count: int = 0
    # ``<bucket>/<name>`` of the item currently being processed; None during
    # ``finishing``.
    item_id: str | None = None
    # Files and folders inspected so far during the item's freshness check.
    entries_checked: int = 0
    removed_count: int = 0
    kept_count: int = 0


class StorageLeftoversCleanCancelParams(ProtocolModel):
    # Client-chosen id from ``storage/leftovers/clean``.
    operation_id: str = Field(min_length=1)


class StorageLeftoversCleanCancelResponse(ProtocolModel):
    cancelled: bool = False


class StorageSessionsDeleteParams(ProtocolModel):
    session_ids: list[str] = Field(default_factory=list)


type StorageSessionKeptReason = Literal["in_use", "not_found", "error"]


class StorageSessionKept(ProtocolModel):
    id: str
    reason: StorageSessionKeptReason


class StorageSessionsDeleteResponse(ProtocolModel):
    removed: list[str] = Field(default_factory=list)
    kept: list[StorageSessionKept] = Field(default_factory=list)
    # The worktrees the deletes freed, and those kept with why.
    removed_worktree_ids: list[str] = Field(default_factory=list)
    kept_worktrees: list[StorageLeftoverKept] = Field(default_factory=list)
    # The removed sessions' histories and the removed worktrees, as the last
    # measurement sized them.
    freed_bytes: int = 0
    # A removed worktree was not measured yet: ``freed_bytes`` is a floor.
    freed_bytes_at_least: bool = False


class StorageUsageRefreshParams(ProtocolModel):
    # Skip when the snapshot is younger than this and not stale.
    max_age_ms: int | None = Field(default=None, ge=0)
    # Re-measure every worktree.
    full: bool = False
    # Wait up to 60 s for the worktree folders of these sessions to go.
    wait_for_session_ids: list[str] = Field(default_factory=list)


class StorageUsageRefreshResponse(ProtocolModel):
    started: bool
    reason: StorageUsageRefreshReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The scan whose result answers this request: the ``scanId`` of the
    # ``storage/usage/updated`` that ends it. None when nothing will
    # (``fresh``), and from a server before it. With ``waitForSessionIds`` or
    # ``full`` it always starts after the request; a plain refresh answered
    # ``already_running`` or ``running_elsewhere`` gets one started before.
    scan_id: int | None = Field(default=None, exclude_if=lambda value: value is None)


class StorageUsageUpdatedParams(StorageUsageReadResponse):
    # Increases per app-server process.
    event_id: int = Field(default=0, ge=0)
    # False when a waited-for worktree was still there after 60 s.
    complete: bool = True
    # The scan this event belongs to: sent with ``refreshing`` when it
    # starts and with its result, success or ``failed``. Increases per
    # app-server process. None for an event tied to no scan, and from a
    # server before it.
    scan_id: int | None = Field(default=None, exclude_if=lambda value: value is None)


class BackgroundProcessStopParams(ProtocolModel):
    session_id: str
    process_id: str


class BackgroundProcessStopResponse(ProtocolModel):
    process_id: str
    status: Literal["running", "completed", "failed", "stopped", "orphaned"]
    exit_code: int | None = None


class McpAppReadResourceParams(ProtocolModel):
    """Read a resource of an MCP server for its MCP App.

    ``server`` is the name a ``PluginMcpAppReference`` or a
    ``McpServerAppReference`` carries.
    """

    session_id: str
    server: str
    uri: str


class McpAppPluginSource(ProtocolModel):
    """A plugin's own MCP server, named by the plugin's install folder."""

    kind: Literal["plugin"] = "plugin"
    plugin_name: str
    plugin_root: str


class McpAppServerSource(ProtocolModel):
    """An MCP server of the user's or the project's Vibe config.

    ``fingerprint`` changes when what runs or where it connects changes, and
    only then: a host gives the app an origin of its own per fingerprint, so
    a server that now runs other code gets none of its former app's storage.
    """

    kind: Literal["mcp_server"] = "mcp_server"
    server: str
    fingerprint: str


type McpAppSource = McpAppPluginSource | McpAppServerSource


class McpAppReadResourceResponse(ProtocolModel):
    """The MCP ``resources/read`` result, as the server sent it.

    ``source`` says whose server answered, from the session's own catalogs: a
    host derives the app's origin from it, never from what its client sent.
    """

    contents: list[dict[str, JsonValue]]
    source: Annotated[
        McpAppPluginSource | McpAppServerSource, Field(discriminator="kind")
    ]
    meta: dict[str, JsonValue] | None = Field(
        default=None, alias="_meta", exclude_if=lambda value: value is None
    )


class McpAppCallToolParams(ProtocolModel):
    """Call a tool of an MCP server for its MCP App."""

    session_id: str
    server: str
    tool_name: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class McpAppToolResult(ProtocolModel):
    """The MCP ``tools/call`` result, as the server sent it."""

    content: list[dict[str, JsonValue]]
    structured_content: dict[str, JsonValue] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    meta: dict[str, JsonValue] | None = Field(
        default=None, alias="_meta", exclude_if=lambda value: value is None
    )
    is_error: bool = False


class McpAppCallToolResponse(ProtocolModel):
    result: McpAppToolResult


class BackgroundProcessOutputParams(ProtocolModel):
    session_id: str
    process_id: str
    from_end: bool
    cursor: int = Field(ge=0, strict=True)
    wait_ms: int = Field(ge=0, le=5_000, strict=True)
    max_bytes: int = Field(ge=1, le=64_000, strict=True)


class BackgroundProcessOutputAvailableResponse(ProtocolModel):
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


class BackgroundProcessOutputUnavailableResponse(ProtocolModel):
    availability: Literal["unavailable"] = "unavailable"
    process_id: str


BackgroundProcessOutputResponse = Annotated[
    BackgroundProcessOutputAvailableResponse
    | BackgroundProcessOutputUnavailableResponse,
    Field(discriminator="availability"),
]


class SessionReadyWaitParams(ProtocolModel):
    session_id: str
    # Also wait for the connector and MCP loads, each bounded by its own
    # timeout: for a client that sends one message and never a second, which
    # would otherwise run without tools found after it started.
    integrations: bool = False
    # Also wait for the model catalog fetch the session opened with, within its
    # cap, even when the session's model does not depend on it: for a client
    # that lists the models once, when the session opens.
    model_catalog: bool = False


class SessionReadyReadResponse(ProtocolModel):
    ready: bool


class SessionReadyWaitResponse(ProtocolModel):
    ready: bool = True
    init_duration_ms: int | None = None


class AccountReadParams(ProtocolModel):
    session_id: str


class AccountReadResponse(ProtocolModel):
    account: AccountView


class IdentityReadParams(ProtocolModel):
    session_id: str


class IdentityReadResponse(ProtocolModel):
    identity: IdentityView | None = None


class ProviderAuthReadParams(ProtocolModel):
    session_id: str


class ProviderAuthReadResponse(ProtocolModel):
    auth: ProviderAuthView


class SessionRewindReadParams(ProtocolModel):
    session_id: str
    entry_id: str


class SessionRewindReadResponse(ProtocolModel):
    has_file_changes: bool
    paths: list[str] = Field(default_factory=list)
    # Whether conversation precedes the entry, so a summary up to it has something to summarize.
    has_earlier: bool = False


class SessionRewindParams(ProtocolModel):
    session_id: str
    entry_id: str
    restore_files: bool = False
    inplace: bool = False
    # Without it, a session whose background processes run refuses the rewind
    # with a CONFLICT whose data reason is "background_processes_running".
    stop_background_processes: bool = False


class SessionRewindResponse(ProtocolModel):
    message: str
    restore_errors: list[str]
    restored_paths: list[str]
    state: PublicSessionState
    session_log: SessionLogSummary


class SessionRewindSummarizeParams(ProtocolModel):
    """Replace part of the conversation around a user message with a summary, in place.

    ``from_here`` summarizes the message and everything after it;
    ``up_to_here`` summarizes everything before it. ``extra_instructions``
    guide the summary, as for ``session/compact``.
    """

    session_id: str
    entry_id: str
    scope: Literal["from_here", "up_to_here"]
    extra_instructions: str = ""
    # As for session/rewind: without it, a session whose background processes
    # run refuses the summary with a CONFLICT whose data reason is
    # "background_processes_running".
    stop_background_processes: bool = False


class SessionRewindSummarizeResponse(ProtocolModel):
    summary: str
    state: PublicSessionState
    session_log: SessionLogSummary


class SessionRelocateParams(ProtocolModel):
    session_id: str
    cwd: str


class SessionRelocateResponse(ProtocolModel):
    state: PublicSessionState


class SessionMoveToLocalProject(ProtocolModel):
    kind: Literal["local"] = "local"
    id: str = Field(min_length=1)


class SessionMoveToNoProject(ProtocolModel):
    kind: Literal["none"] = "none"


type SessionMoveTarget = Annotated[
    SessionMoveToLocalProject | SessionMoveToNoProject, Field(discriminator="kind")
]


class SessionMoveParams(ProtocolModel):
    session_id: str
    project: SessionMoveTarget


class SessionMoveResponse(ProtocolModel):
    state: PublicSessionState


class ReviewStateParams(ProtocolModel):
    session_id: str


class ReviewStateResponse(ProtocolModel):
    files: list[ReviewFile]
    scopes: list[ReviewScope]


class ReviewBaselineParams(ProtocolModel):
    session_id: str
    path: str


class ReviewBaselineResponse(ProtocolModel):
    content: str


class ReviewTurnDiffParams(ProtocolModel):
    session_id: str
    path: str
    owner: ReviewOwner


class ReviewTurnDiffResponse(ProtocolModel):
    status: ReviewFileStatus
    baseline: str
    current: str


class ReviewHunksParams(ProtocolModel):
    session_id: str
    path: str
    owner: ReviewOwner | None = None


class ReviewHunksResponse(ProtocolModel):
    hunks: list[ReviewHunk]


class ReviewMutationParams(ProtocolModel):
    session_id: str
    target: ReviewTarget


# --- Session artifacts (mirrors ts/packages/code-server-contract/src/artifact) ---
# Spelled out here rather than imported from vibe.core.session.artifacts, same
# as the other wire models: the wire contract is the stable surface, the core
# models are the storage format behind it.

PullRequestLifecycleStateWire = Literal["draft", "open", "merged", "closed"]


class PublicPullRequestSharedEnrichment(ProtocolModel):
    """Enrichment fields shared by both PR/MR detail variants.

    ``pr_status`` and ``checks`` arrive in Phase 4 (provider sync); they stay
    optional on the wire — shared with cloud sessions where Phase 4 does not
    run, and optional in both directions for rolling deploys (Zod strips
    unknown keys; older clients drop them, newer clients parse payloads
    without them).

    ``pr_status``, ``pr_status_reason`` and ``checks`` are app-server-wire-only: the Rust CLI's
    bottom bar and artifacts modal read them here, while the Code Web
    contract (``code-server-contract/artifact/details``) does not declare
    them — TS consumers derive the status from the raw ``checks_status`` /
    ``review_decision`` / ``merge_status`` fields instead.
    """

    source_branch: str | None = None
    target_branch: str | None = None
    author: str | None = None
    state: PullRequestLifecycleStateWire | None = None
    is_in_merge_queue: bool = False
    is_auto_merge_enabled: bool | None = None
    provider_created_at: str | None = None
    provider_updated_at: str | None = None
    provider_closed_at: str | None = None
    provider_merged_at: str | None = None
    merge_commit_sha: str | None = None
    pr_status: Literal["action_needed", "waiting", "mergeable"] | None = None
    pr_status_reason: (
        Literal[
            "changes_requested",
            "checks_failing",
            "conflicts",
            "checks_pending",
            "review_required",
            "merge_blocked",
        ]
        | None
    ) = None
    checks: PublicChecksSummary | None = None
    checks_status: Literal["none", "pending", "passing", "failing"] | None = None
    optional_checks_status: Literal["none", "pending", "passing", "failing"] | None = (
        None
    )
    review_decision: (
        Literal["none", "review_required", "changes_requested", "approved"] | None
    ) = None
    merge_status: Literal["unknown", "mergeable", "blocked", "conflicting"] | None = (
        None
    )


class PublicCheckStatus(ProtocolModel):
    """One CI check entry (Phase 4, mirrors CheckStatusSchema)."""

    name: str
    status: Literal["pass", "fail", "pending"]
    url: str = ""


class PublicChecksSummary(ProtocolModel):
    """CI checks summary (Phase 4, the FR3.1 detail).

    ``null`` means "no CI data"; ``state: "none"`` means the provider
    answered and there are no checks.
    """

    state: Literal["pass", "fail", "pending", "none"]
    checked_at: str = ""
    checks: list[PublicCheckStatus] = Field(default_factory=list)


class PublicGitHubPullRequestDetails(PublicPullRequestSharedEnrichment):
    kind: Literal["pull_request"] = "pull_request"
    schema_version: int = 1
    repo_host: str
    repo_owner: str
    repo_name: str
    pull_request_number: int | None = None


class PublicGitLabMergeRequestDetails(PublicPullRequestSharedEnrichment):
    kind: Literal["pull_request"] = "pull_request"
    schema_version: int = 1
    repo_host: str
    # Optional here (documented deviation from the Code Web contract, which
    # requires repoId): when glab cannot resolve the numeric id, the artifact
    # is still recorded with a project_path-based external key.
    repo_id: int | None = None
    project_path: str
    merge_request_iid: int


type PublicPullRequestArtifactDetails = (
    PublicGitHubPullRequestDetails | PublicGitLabMergeRequestDetails
)


class PublicSessionArtifact(ProtocolModel):
    """Wire format of a session artifact — identical to the Code Web contract."""

    id: str
    session_id: str
    kind: Literal["pull_request"] = "pull_request"
    provider: Literal["github", "gitlab"]
    # Stable dedupe key: "github.com/org/repo/pull/123" or
    # "gitlab.com/42/merge_requests/7".
    external_key: str
    external_url: str
    display_title: str | None = None
    discovered_at: str
    viewed_at: str | None = None
    details: PublicPullRequestArtifactDetails | None = None


class PublicWorktreeArtifact(ProtocolModel):
    """A git worktree the session created.

    Listed apart from ``artifacts``: clients built before this kind validate
    every entry there as a PR/MR.
    """

    id: str
    session_id: str
    path: str
    branch: str
    repo_root: str
    discovered_at: str


class ArtifactsListParams(ProtocolModel):
    session_id: str


class SetAutoMergeArtifactAction(ProtocolModel):
    type: Literal["setAutoMerge"] = "setAutoMerge"
    enabled: bool


class DismissArtifactAction(ProtocolModel):
    type: Literal["dismiss"] = "dismiss"


type PullRequestArtifactAction = Annotated[
    SetAutoMergeArtifactAction | DismissArtifactAction, Field(discriminator="type")
]
type ArtifactAction = PullRequestArtifactAction


class ArtifactsListResponse(ProtocolModel):
    artifacts: list[PublicSessionArtifact]
    worktrees: list[PublicWorktreeArtifact] = Field(default_factory=list)


class ArtifactsMarkViewedParams(ProtocolModel):
    session_id: str
    artifact_ids: list[str]


class ArtifactsSyncParams(ProtocolModel):
    """Read a session's PRs/MRs from their provider at once.

    The Desktop sends it when the user looks at a session or a project. The
    reads arrive as ``artifacts/updated``: on the session's event stream when
    it is attached, to ``artifacts/subscribe`` otherwise.
    """

    session_id: str


class ArtifactsRunActionParams(ProtocolModel):
    """Run an action on an artifact, at its provider or in the session.

    Only on the user's click: no agent tool or default sends it.
    """

    session_id: str
    artifact_id: str
    action: ArtifactAction


class ArtifactsRunActionResponse(ProtocolModel):
    artifact: PublicSessionArtifact


class ConfigSchemaReadParams(ProtocolModel):
    pass


class ConfigSchemaReadResponse(ProtocolModel):
    config_schema_version: str
    config_schema: dict[str, JsonValue] = Field(alias="schema")


class ConfigReloadParams(ProtocolModel):
    session_id: str
    reload_runtime: bool = True


class ConfigProxyReadParams(ProtocolModel):
    session_id: str


class ConfigProxyReadResponse(ProtocolModel):
    settings: ProxySettingsView


class ConfigProxyWriteParams(ProtocolModel):
    session_id: str
    changes: dict[str, str | None]


class AgentsListParams(ProtocolModel):
    session_id: str | None = None


class AgentsListResponse(ProtocolModel):
    active: AgentSummary
    agents: list[AgentSummary]
    active_approval_policy: ApprovalPolicySummary
    approval_policies: list[ApprovalPolicySummary]


class AgentSwitchParams(ProtocolModel):
    session_id: str
    agent_name: str


class ApprovalPolicySwitchParams(ProtocolModel):
    session_id: str
    approval_policy: str


type NonNegativeStrictInt = Annotated[StrictInt, Field(ge=0)]


class SessionSettingsUpdateParams(ProtocolModel):
    session_id: str
    max_turns: NonNegativeStrictInt | None = None
    max_tokens: NonNegativeStrictInt | None = None

    @model_validator(mode="after")
    def require_update(self) -> SessionSettingsUpdateParams:
        if self.max_turns is None and self.max_tokens is None:
            raise ValueError("At least one session setting must be provided")
        return self


class RuntimeSnapshot(ProtocolModel):
    config: ConfigView
    active_agent: AgentSummary
    agents: list[AgentSummary]
    active_approval_policy: ApprovalPolicySummary
    approval_policies: list[ApprovalPolicySummary]
    skills: list[SkillSummary]
    tools: list[ToolSummary]
    stats: AgentStatsSnapshot
    context_window: int
    issues: list[ConfigIssue]
    hooks_count: int
    connectors: ConnectorCounts
    mcp: MCPState
    bypass_tool_permissions: bool = False


class PluginInfoParams(ProtocolModel):
    session_id: str


class PluginInfoResponse(ProtocolModel):
    info: PluginInfo


class PluginReloadParams(ProtocolModel):
    session_id: str


class PluginReloadResponse(ProtocolModel):
    """Reload allocates no identity, and ``plugin/info`` reads the result.

    ``deferred`` is true when a turn is running: the reload then runs at the
    turn boundary, so a read right after it still sees the previous set. It is
    left out otherwise, so a client older than it reads ``{}`` as before.
    """

    deferred: Literal[True] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PluginCatalogReadParams(ProtocolModel):
    session_id: str


class PluginCatalogReadResponse(ProtocolModel):
    plugins: PluginCatalogState


class RuntimeReadParams(ProtocolModel):
    session_id: str


class RuntimeReadResponse(ProtocolModel):
    runtime: RuntimeSnapshot
    session_log: SessionLogSummary
    ready: bool


class RuntimeMutationStatus(StrEnum):
    APPLIED = auto()
    PENDING = auto()


class RuntimeMutationResponse(ProtocolModel):
    """What the mutation produced, and whether the session is running it yet.

    ``runtime`` is always the configuration the mutation produced, so a client
    can render what the user asked for. ``PENDING`` says the session is still
    running the previous one until the turn it is in ends: the Core reads its
    settings when a turn starts, so what it holds cannot be replaced under it.
    """

    runtime: RuntimeSnapshot
    status: RuntimeMutationStatus = RuntimeMutationStatus.APPLIED

    @property
    def applied(self) -> bool:
        return self.status is RuntimeMutationStatus.APPLIED


class RuntimeUpdatedParams(ProtocolModel):
    session_id: str
    runtime: RuntimeSnapshot


class TurnRetryingParams(ProtocolModel):
    session_id: str
    category: PublicRetryCategory
    detail: str


# The ``warning`` code of a connector or MCP server that failed to load in the
# background. Its message names what failed; clients show it once.
INTEGRATIONS_UNAVAILABLE_WARNING: Final = "integrations_unavailable"


class ServerWarningParams(ProtocolModel):
    warning: PublicError


class ServerErrorParams(ProtocolModel):
    error: PublicError


class ConfigMutationResponse(RuntimeMutationResponse):
    stripped_history_images: int = 0


class ConfigFieldKind(StrEnum):
    BOOL = auto()
    ENUM = auto()
    INT = auto()
    FLOAT = auto()
    STR = auto()
    LIST = auto()
    COMPLEX = auto()


class ConfigLayerValueWire(ProtocolModel):
    layer: str
    value: JsonValue = None


class ConfigFieldGroupWire(ProtocolModel):
    name: str
    description: str = ""


class ConfigFieldWire(ProtocolModel):
    name: str
    kind: ConfigFieldKind
    description: str
    # Readable name and settings-screen group; empty from an older server.
    label: str = ""
    group: str = ""
    value: JsonValue = None
    path: str
    popular: bool = False
    enum_choices: list[str] = Field(default_factory=list)
    value_labels: dict[str, str] = Field(default_factory=dict)
    layer_values: list[ConfigLayerValueWire] = Field(default_factory=list)
    # The layer the value comes from, the first of ``layer_values`` unless set.
    origin: str = "default"
    # Whether that layer sits above every layer a write targets (the
    # environment, the org's admin config), so a write would not take effect.
    # Defaulted so a client reading an older server sees every field writable.
    locked: bool = False
    # Write targets whose write would not take effect, with the layer that
    # keeps the value instead; empty from an older server.
    shadowed_by: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _origin_from_layers(self) -> Self:
        if "origin" not in self.model_fields_set and self.layer_values:
            self.origin = self.layer_values[0].layer
        return self


class ConfigEffectiveReadParams(ProtocolModel):
    session_id: str


class ConfigEffectiveReadResponse(ProtocolModel):
    """The whole config the session runs with, credentials redacted.

    Resolved after the agent profile and the session's own options, with
    approval bypass as the session applies it; for records such as a headless
    run's export, not for editing.
    """

    config: dict[str, JsonValue]


class ConfigFieldsReadParams(ProtocolModel):
    session_id: str


class ConfigFieldsReadResponse(ProtocolModel):
    fields: list[ConfigFieldWire]
    targets: list[str]
    # Settings-screen groups in display order.
    groups: list[ConfigFieldGroupWire] = Field(default_factory=list)


class ConfigWriteOpWire(ProtocolModel):
    """One config mutation in a ``config/write`` batch.

    Version skew (ADR 0014): this model is strict (``extra="forbid"``), so an
    older server answers a newer client's unknown field with ``invalidParams``
    and writes nothing.
    """

    op: Literal["set", "remove"]
    path: str
    value: JsonValue = None
    target_layer: str | None = None


class ModelConfigWriteParams(ProtocolModel):
    """A model pick: which model answers, and how hard it thinks."""

    session_id: str
    model_alias: str | None = None
    reasoning_effort: str | None = None
    # Otherwise the pick also becomes the user's default, as a picker's does.
    session_only: bool = False


class ConfigWriteParams(ProtocolModel):
    session_id: str
    ops: list[ConfigWriteOpWire]
    reason: str = "config write"
    reload_runtime: bool = False


class ConfigWriteResponse(ConfigMutationResponse):
    rejected: bool = False
    # Why a rejected write was refused, in words the user can act on.
    reason: str | None = None
    failures: list[str] = Field(default_factory=list)
    # Paths the write persisted whose value another layer still decides, so the
    # session does not run the value written: a higher layer (the project
    # config over the user's, the environment, the org's admin config), or the
    # merge dropping the target's value (a project's telemetry opt-in). Session
    # overrides and the agent profile never count. A warning: the write is kept
    # and takes effect once that layer lets go.
    shadowed: list[ConfigShadowedWrite] = Field(default_factory=list)

    @property
    def applied(self) -> bool:
        return super().applied and not self.rejected and not self.failures


class ConfigShadowedWrite(ProtocolModel):
    path: str
    # The layer whose value the session runs instead.
    origin: str


class TelemetrySettingView(ProtocolModel):
    """``enable_telemetry`` as a session opened now outside any project would
    run it. A trusted project config or an agent profile may turn it off for
    its own sessions, never on, so a session runs this value or ``False``.

    ``origin`` is the layer the value comes from; ``locked`` says a write to the
    user config would not change it, because the environment or the org's
    admin config decides it.
    """

    enabled: bool
    origin: str
    locked: bool


class TelemetrySettingReadParams(ProtocolModel):
    pass


class TelemetrySettingReadResponse(ProtocolModel):
    setting: TelemetrySettingView


class BrowserDomainAllowParams(ProtocolModel):
    origin: str


class BrowserDomainAllowResponse(ProtocolModel):
    origin: str | None = None
    added: bool = False
    rejected: bool = False
    reason: str | None = None
    failures: list[str] = Field(default_factory=list)


class TelemetrySettingUpdateParams(ProtocolModel):
    enabled: bool


class TelemetrySettingUpdateResponse(ProtocolModel):
    # The setting after the update, or as it stands when refused.
    setting: TelemetrySettingView
    rejected: bool = False
    # Why a rejected update was refused, in words the user can act on.
    reason: str | None = None
    failures: list[str] = Field(default_factory=list)


class PrAutomationSettingView(ProtocolModel):
    enabled: bool
    origin: str
    locked: bool


class PrAutomationDefaultsView(ProtocolModel):
    available: bool
    auto_fix: PrAutomationSettingView
    auto_merge: PrAutomationSettingView
    archive_on_merge: PrAutomationSettingView


class PrAutomationDefaultsReadParams(ProtocolModel):
    pass


class PrAutomationDefaultsReadResponse(ProtocolModel):
    settings: PrAutomationDefaultsView


class PrAutomationDefaultsUpdateParams(ProtocolModel):
    auto_fix: bool | None = None
    auto_merge: bool | None = None
    archive_on_merge: bool | None = None


class PrAutomationDefaultsUpdateResponse(ProtocolModel):
    settings: PrAutomationDefaultsView
    rejected: bool = False
    reason: str | None = None
    failures: list[str] = Field(default_factory=list)


class ConfigSubscribeParams(ProtocolModel):
    pass


class StoredSessionSubscribeParams(ProtocolModel):
    pass


class StoredSessionUpdatedParams(ProtocolModel):
    """Sent to a connection that called ``session/stored/subscribe`` when its
    process changed a session in the store, such as another session's tool
    renaming or archiving it: the client re-reads that session.
    ``earlier_session_ids`` are the ids it had before a ``/clear``, which a
    client may still name it by.
    """

    session_id: str
    earlier_session_ids: list[str] = Field(default_factory=list)


class ConfigChangedParams(ProtocolModel):
    """The config a session opened now would run may have changed: re-read it.

    Sent to a connection that called ``config/subscribe`` when the org's admin
    config or the model catalog the process holds changes, a session-less
    settings write lands, or a connection stores or clears a credential.
    """


class ConfigReadParams(ProtocolModel):
    session_id: str | None = None
    cwd: str | None = None
    # A model picker opening: fetch a catalog that locks a model now, whatever
    # its age, and answer once the fetch ends.
    refresh_model_catalog: bool = False


class ConfigReadResponse(ProtocolModel):
    config: ConfigView
    stripped_history_images: int = 0
    skills_count: int = 0
    hooks_count: int = 0
    mcp_servers_total: int = 0
    mcp_servers_enabled: int = 0


class SkillsListParams(ProtocolModel):
    """Without a session, lists what a session opened in ``cwd`` would offer."""

    session_id: str | None = None
    cwd: str | None = None
    trust_workspace: bool = False


class SkillsListResponse(ProtocolModel):
    skills: list[SkillSummary]


class SkillsLocalListParams(ProtocolModel):
    project_root: str | None = None
    # Apply the project's own config layers, as a session trusting it would.
    trust_workspace: bool = False


class LocalSkillSummary(ProtocolModel):
    # The folder; ``skill_name`` is the frontmatter name toggles act on.
    name: str
    skill_name: str
    description: str
    path: str
    enabled: bool
    # A pattern or another config layer decides ``enabled``.
    locked: bool


class SkillsLocalListResponse(ProtocolModel):
    skills: list[LocalSkillSummary]


class SkillsLocalReadParams(ProtocolModel):
    name: str
    project_root: str | None = None
    # Apply the project's own config layers, as a session trusting it would.
    trust_workspace: bool = False


class LocalSkillView(ProtocolModel):
    name: str
    skill_name: str
    description: str
    body: str
    assets: dict[str, str]
    # Capped: a folder like node_modules would otherwise send thousands.
    skipped_paths: list[str]
    path: str
    version: str
    enabled: bool
    locked: bool


class SkillsLocalReadResponse(ProtocolModel):
    skill: LocalSkillView


class SkillsLocalWriteParams(ProtocolModel):
    name: str
    description: str
    body: str
    assets: dict[str, str] = Field(default_factory=dict)
    expected_version: str | None = None
    # Applied on create only, even over an "off" a deleted namesake left.
    enabled: bool | None = None
    project_root: str | None = None
    # Apply the project's own config layers, as a session trusting it would.
    trust_workspace: bool = False


class SkillsLocalWriteResponse(ProtocolModel):
    skill: LocalSkillView


class SkillsLocalDeleteParams(ProtocolModel):
    name: str
    project_root: str | None = None
    # Other checkouts whose skills share the skill's on/off by name; while one
    # still has it, the delete keeps the "off".
    other_project_roots: list[str] = Field(default_factory=list)


class SkillsLocalSetEnabledParams(ProtocolModel):
    name: str
    enabled: bool
    project_root: str | None = None
    # Apply the project's own config layers, as a session trusting it would.
    trust_workspace: bool = False


class SkillsLocalSetEnabledResponse(ProtocolModel):
    skill: LocalSkillSummary


type LocalSkillRefusalReason = Literal[
    "in_the_way",
    "skipped_file",
    "locked",
    "not_a_project_folder",
    "unreadable",
    "namespace_collision",
    "registry_unreachable",
]


class LocalSkillRefusalData(ProtocolModel):
    reason: LocalSkillRefusalReason
    # For ``namespace_collision``: the plugins that are on under the same
    # namespace, so a client can name them or turn them off first.
    collides_with: list[str] = Field(default_factory=list)


class PluginsLocalListParams(ProtocolModel):
    project_root: str | None = None
    # Apply the project's own config layers, as a session trusting it would.
    trust_workspace: bool = False
    # Without ``project_root``: the linked checkouts to compare with, each
    # resolved as a session trusting it would. Where one differs from the
    # default, the plugin's row lists it in ``exceptions``.
    linked_project_roots: list[str] = Field(default_factory=list)


class LocalPluginComponent(ProtocolModel):
    kind: PluginComponentKind
    name: str
    # What it does, as its own definition says; the command or address of a
    # server, the tools of a connector, the language of a library.
    description: str | None


# Restates ``vibe.core.plugins.unsupported.UnsupportedPart`` rather than
# importing it: protocol models must not pull in the plugin resolver. A test
# keeps the two equal (``test_the_catalogue_mirrors_every_closed_set_core_declares``).
type PluginUnsupportedPart = Literal["view", "mcp_app", "volumes"]


type LocalPluginConnectorStatus = Literal[
    "connected", "not_connected", "unavailable", "unknown"
]


class LocalPluginConnector(ProtocolModel):
    """A connector a plugin's ``connectors.json`` needs, as the account has it.

    ``connected``: the account has it connected. ``not_connected``: the
    account has it but the user has not connected it yet. ``unavailable``: the
    account has no connector of that name it can connect. ``unknown``: no
    connector catalog is held yet (signed out, connectors off, or not fetched
    yet).
    """

    # As ``connectors.json`` names it: the connector's alias in the catalog.
    id: str
    # The catalog's name for it; None when the catalog does not have it.
    display_name: str | None = None
    # The connector's own id, which its page in Connections opens by (an alias
    # can differ from the connector's name); None when the catalog lacks it.
    connector_id: str | None = None
    status: LocalPluginConnectorStatus
    # The tools the plugin uses, as ``connectors.json`` lists them.
    tools: list[str] = Field(default_factory=list)


type LocalPluginEffective = Literal["on", "off", "clash", "unavailable"]


class LocalPluginException(ProtocolModel):
    """A linked checkout where sessions get the plugin another way."""

    project_root: str
    effective: LocalPluginEffective
    # For ``clash``: the plugins on there under the same namespace.
    collides_with: list[str] = Field(default_factory=list)


class LocalPluginStarterPrompt(ProtocolModel):
    # By locale, always with ``en``; None when the plugin is sent with no text
    # of its own (``submit`` is then true).
    prompt: dict[str, str] | None = None
    # Sent at once, rather than put in the composer for the user to finish.
    submit: bool = False


class LocalPluginSummary(ProtocolModel):
    """A plugin's row. A ``remote`` (library) plugin's row comes from
    le-chat's list whether downloaded or not, so a download does not change
    it: its ``version`` is ``plugin.json``'s as le-chat read it (None when not
    read), ``components`` is empty, and its page reads them with
    ``plugins/local/details`` (DSK-2542).
    """

    name: str
    display_name: str | None
    description: str
    version: str | None
    author: str | None
    scope: Literal["builtin", "global", "project", "remote"]
    source_format: str
    root: str
    # Kept for older clients: Vibe Desktop's list no longer reads it (rows
    # look the same for every plugin), and a plugin's page reads
    # ``plugins/local/details`` instead. Empty for a ``remote`` plugin.
    components: list[LocalPluginComponent]
    enabled: bool
    # Another config layer decides ``enabled``.
    locked: bool
    # Vibe's own plugin: always on, whatever the config says.
    required: bool
    # On, but sharing its namespace with these plugins that are on too, so none
    # of them reaches a session until one is turned off.
    collides_with: list[str] = Field(default_factory=list)
    # The connectors its ``connectors.json`` needs, in its order.
    connectors: list[LocalPluginConnector] = Field(default_factory=list)
    # What a new session gets where no linked project applies. ``unavailable``:
    # on, but nothing loads (a library plugin whose package is missing).
    effective: LocalPluginEffective | None = None
    # The linked checkouts (``linked_project_roots``) where that differs.
    exceptions: list[LocalPluginException] = Field(default_factory=list)
    # A ``project`` plugin listed for one of ``linked_project_roots``: which.
    project_root: str | None = None
    # Set for a ``remote`` plugin: the AI Registry plugin it was synced from.
    remote: RemoteRegistryPluginRef | None = None
    # ``ai.mistral.vibe/icon.json`` as the plugin ships it; the page validates
    # and draws it, as Le Chat does.
    icon: JsonValue = None
    # The parts it ships that Vibe does not support yet (Views, MCP Apps,
    # volumes): it loads without them, and the page says so.
    unsupported_parts: list[PluginUnsupportedPart] = Field(default_factory=list)
    # The extension's ``starterPrompt``: the plugin's page starts "Try in
    # chat" with it. None when the plugin declares none.
    starter_prompt: LocalPluginStarterPrompt | None = None


class RemoteRegistryPluginRef(ProtocolModel):
    plugin_id: str
    version: int
    title: str | None = None
    owned_by_user: bool
    sharing_scope: str | None = None
    # Its package could not be downloaded; the plugin is on but not loaded.
    error: str | None = None
    # A sync is downloading its package (it is on, not loaded yet, and has no
    # error) or deleting it (it is off, its package still on this machine).
    pending: Literal["downloading", "removing"] | None = None
    # How far its download has come, 0 to 1, while ``pending`` is
    # ``downloading``; None when le-chat did not say the package's size.
    progress: float | None = None


class LocalPluginIssue(ProtocolModel):
    file: str
    message: str
    # Set for a file inside one of ``linked_project_roots``.
    project_root: str | None = None


class LocalPluginWarning(ProtocolModel):
    """A linked checkout whose config could not be read: it adds no exception."""

    project_root: str


class PluginsLocalListResponse(ProtocolModel):
    plugins: list[LocalPluginSummary]
    issues: list[LocalPluginIssue]
    # A library sync of this app server is running: what it will download or
    # remove may not show in ``remote.pending`` until it has read the list.
    remote_syncing: bool = False
    warnings: list[LocalPluginWarning] = Field(default_factory=list)


class PluginsLocalSetEnabledParams(ProtocolModel):
    name: str
    enabled: bool
    # Turning it on also turns off the plugins on under its namespace, in the
    # same write, instead of refusing with ``namespace_collision``.
    turn_off_collisions: bool = False
    project_root: str | None = None
    # Apply the project's own config layers, as a session trusting it would.
    trust_workspace: bool = False


class PluginsLocalSetEnabledResponse(ProtocolModel):
    plugin: LocalPluginSummary
    # The plugins ``turn_off_collisions`` turned off.
    turned_off: list[str] = Field(default_factory=list)


class PluginsLocalDetailsParams(ProtocolModel):
    """A plugin's page: what its package brings (``plugins/local/details``)."""

    name: str
    # As for ``plugins/local/list``: the project a ``project`` plugin is in.
    project_root: str | None = None
    trust_workspace: bool = False


class LocalPluginContents(ProtocolModel):
    """What a plugin's package brings, as Vibe reads it.

    Read from the plugin's folder, or for a library plugin not on this machine
    from a preview copy of its package by the same reader: the same before and
    after a download (DSK-2542).
    """

    # Its ``plugin.json`` ``version`` and ``author``.
    version: str | None
    author: str | None = None
    components: list[LocalPluginComponent]
    connectors: list[LocalPluginConnector] = Field(default_factory=list)
    unsupported_parts: list[PluginUnsupportedPart] = Field(default_factory=list)


class PluginsLocalDetailsResponse(ProtocolModel):
    # None when the package could not be read: a library plugin whose preview
    # could not be downloaded (offline and never opened, or an error). What it
    # brings is then not known, not nothing.
    contents: LocalPluginContents | None


SkillScopeArg = str


class SkillsInstalledParams(ProtocolModel):
    session_id: str


class SkillsInstalledResponse(ProtocolModel):
    skills: list[SkillSummary]
    issues: list[ConfigIssue] = Field(default_factory=list)
    """Skill files and manifests that failed to load, so a browser can list them."""


class SkillsCatalogParams(ProtocolModel):
    session_id: str


class SkillsCatalogResponse(ProtocolModel):
    skills: list[SkillCatalogEntry]
    updates: dict[str, int] = Field(default_factory=dict)
    loaded: bool = False
    project_available: bool = False
    authenticated: bool = True


class SkillsVersionsParams(ProtocolModel):
    session_id: str
    skill_id: str


class SkillsVersionsResponse(ProtocolModel):
    versions: list[SkillVersionView]


class SkillsUpdatesParams(ProtocolModel):
    session_id: str


class SkillsUpdatesResponse(ProtocolModel):
    updates: list[SkillUpdateView]


class SkillsDetailParams(ProtocolModel):
    session_id: str
    skill_id: str
    version: int | None = None


class SkillsDetailResponse(ProtocolModel):
    detail: SkillDetailView | None = None
    body: str | None = None


class SkillsImportParams(ProtocolModel):
    session_id: str
    skill_id: str
    version: int | None = None
    alias: str | None = None
    # "session" pins the skill for this session only and writes no manifest.
    scope: SkillScopeArg = "global"


class SkillsSetVersionParams(ProtocolModel):
    session_id: str
    name: str
    version: int
    scope: SkillScopeArg = "global"


class SkillsSetLatestParams(ProtocolModel):
    session_id: str
    name: str
    scope: SkillScopeArg = "global"


class SkillsSetAliasParams(ProtocolModel):
    session_id: str
    name: str
    alias: str
    scope: SkillScopeArg = "global"


class SkillsRemoveParams(ProtocolModel):
    session_id: str
    name: str
    scope: SkillScopeArg = "global"


class SkillsSetEnabledParams(ProtocolModel):
    session_id: str
    name: str
    enabled: bool


class SkillsDeleteLocalParams(ProtocolModel):
    """Delete the folder of the local skill ``skills/installed`` lists at ``path``."""

    session_id: str
    path: str


class SkillsConvertLocalParams(ProtocolModel):
    session_id: str
    name: str
    scope: SkillScopeArg = "global"


class SkillsConvertResponse(RuntimeMutationResponse):
    converted: bool = False


class SkillsSessionImportResponse(RuntimeMutationResponse):
    """A ``skills/import`` with scope ``session``."""

    skill_name: str
    """What the session loads the pick as; a clash with another skill renames it."""


class DiagnosticsLogsReadParams(ProtocolModel):
    session_id: str
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class DiagnosticsLogsReadResponse(ProtocolModel):
    logs: DebugLogPage


class LogLevelReadParams(ProtocolModel):
    pass


class LogLevelResponse(ProtocolModel):
    """This app-server process's log-level chain, as the settings surface reads it."""

    session: str | None = None
    env: str | None = None
    config: str | None = None
    effective: str


class LogLevelWriteParams(ProtocolModel):
    session_id: str
    # A level for this process only, until it restarts. Absent means keep.
    session_override: str | None = None
    # The config layer's `log_level`: a level persists it, null clears it back
    # to the layer default. Absent means keep.
    config_level: str | None = None


class ConnectorCatalogToolView(ProtocolModel):
    name: str
    description: str | None = None


class ConnectorCatalogEntryView(ProtocolModel):
    alias: str
    display_name: str
    readiness: Literal[
        "ready", "needs_auth", "needs_setup", "needs_connect", "unavailable"
    ]
    auth_action: Literal[
        "none", "oauth", "credentials_setup", "no_auth_connect", "unknown"
    ]
    tools: list[ConnectorCatalogToolView] = Field(default_factory=list)
    diagnostic: str | None = None


class ConnectorCatalogView(ProtocolModel):
    disposition: Literal["memory", "fresh_cache", "not_loaded", "unavailable"]
    catalog_revision: str | None = None
    connectors: list[ConnectorCatalogEntryView] = Field(default_factory=list)


class ConnectorSelectionView(ProtocolModel):
    alias: str
    disabled: bool
    disabled_tools: list[str] = Field(default_factory=list)
    state: Literal["resolved", "pending"]


class SessionConnectorToolView(ProtocolModel):
    name: str
    description: str | None = None
    enabled: bool


class SessionConnectorSourceView(ProtocolModel):
    alias: str
    display_name: str
    status: Literal[
        "disabled",
        "connected",
        "needs_auth",
        "needs_setup",
        "needs_connect",
        "unavailable",
    ]
    tools: list[SessionConnectorToolView] = Field(default_factory=list)
    error: str | None = None


class SessionConnectorStateView(ProtocolModel):
    accepted_catalog_revision: str
    accepted_selection_revision: str
    route_revision: str
    sources: list[SessionConnectorSourceView] = Field(default_factory=list)


class ConnectorCatalogReadParams(ProtocolModel):
    session_id: str | None = None


class ConnectorCatalogReadResponse(ProtocolModel):
    catalog: ConnectorCatalogView
    selections: list[ConnectorSelectionView] = Field(default_factory=list)
    session: SessionConnectorStateView | None = None
    manage_url: str | None = None
    private_connectors_hidden: bool = False


class ConnectorCatalogRefreshParams(ProtocolModel):
    session_id: str | None = None


class ConnectorCatalogMutationResponse(ProtocolModel):
    catalog_revision: str | None = None
    selection_revision: str | None = None
    accepted_catalog_revision: str | None = None
    accepted_selection_revision: str | None = None
    route_revision: str | None = None
    runtime: RuntimeSnapshot | None = None
    pending_selection: bool = False


class ConnectorCatalogToggleParams(ProtocolModel):
    alias: str
    disabled: bool
    tool_name: str | None = None
    session_id: str | None = None


class ConnectorCatalogAuthRequestParams(ProtocolModel):
    session_id: str
    alias: str


class ConnectorCatalogConnectParams(ProtocolModel):
    session_id: str
    alias: str


class ConnectorCatalogAuthRequestResponse(ProtocolModel):
    request_id: str
    session_id: str
    alias: str
    accepted_catalog_revision: str


class ConnectorAuthRequiredParams(ProtocolModel):
    session_id: str
    alias: str
    accepted_catalog_revision: str
    reason: Literal["needs_auth", "needs_setup", "gateway_rejected"]


class ConnectorAuthUrlParams(ConnectorAuthRequiredParams):
    request_id: str
    url: str


class ConnectorAuthFailedParams(ConnectorAuthRequiredParams):
    request_id: str
    code: Literal["auth_url_unavailable", "stale_request"]


class ConnectorsReadParams(ProtocolModel):
    session_id: str


class ConnectorsReadResponse(ProtocolModel):
    counts: ConnectorCounts


class ConnectorAuthReadParams(ProtocolModel):
    session_id: str
    name: str


class ConnectorAuthReadResponse(ProtocolModel):
    url: str | None = None


class ConnectorRefreshParams(ProtocolModel):
    session_id: str
    name: str


class ConnectorRefreshResponse(ProtocolModel):
    tool_count: int
    runtime: RuntimeSnapshot


class MCPReadParams(ProtocolModel):
    session_id: str


class MCPReadResponse(ProtocolModel):
    mcp: MCPState


class MCPRefreshParams(ProtocolModel):
    session_id: str


class MCPToggleParams(ProtocolModel):
    session_id: str | None = None
    name: str
    source: Literal["server", "connector"]
    disabled: bool
    tool_name: str | None = None


class MCPAddParams(ProtocolModel):
    session_id: str | None = None
    url: str | None = None
    name: str | None = None
    scopes: list[str] = Field(default_factory=list)
    transport: MCPAddTransport | Literal["stdio"] = "streamable-http"
    allow_insecure_http: bool = False
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    api_key_env: str | None = None
    api_key_header: str | None = None
    api_key_format: str | None = None
    startup_timeout_sec: float | None = Field(default=None, allow_inf_nan=False)
    tool_timeout_sec: float | None = Field(default=None, allow_inf_nan=False)


class MCPAddResponse(ProtocolModel):
    name: str
    url: str | None = None
    created: bool
    runtime: RuntimeSnapshot | None = None


class MCPCatalogMutationResponse(ProtocolModel):
    runtime: RuntimeSnapshot | None = None


class MCPRemoveParams(ProtocolModel):
    session_id: str | None = None
    name: str


class MCPRemoveResponse(ProtocolModel):
    name: str
    removed: bool
    runtime: RuntimeSnapshot | None = None


class MCPLogoutParams(ProtocolModel):
    session_id: str | None = None
    name: str


class MCPLoginParams(ProtocolModel):
    session_id: str | None = None
    name: str


class MCPAuthUrlParams(ProtocolModel):
    name: str
    url: str


class MCPAuthRequiredParams(ProtocolModel):
    session_id: str
    name: str
    descriptor_revision: str
    observed_connection_revision: str | None = None


class ShellRunParams(ProtocolModel):
    """Internal DTO driving ``ShellController.run`` (no longer a wire model)."""

    session_id: str
    operation_id: str
    command: str
    timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    cwd: str | None = None


class ShellRunResponse(ProtocolModel):
    """Internal DTO carrying a shell result to the effect/context builders."""

    operation_id: str
    command: str
    cwd: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int
    timed_out: bool = False
    interrupted: bool = False


class SessionLogReadParams(ProtocolModel):
    session_id: str


class SessionLogReadResponse(ProtocolModel):
    log: SessionLogSummary


class ContextCategoryId(StrEnum):
    SYSTEM = auto()
    TOOLS = auto()
    SKILLS = auto()
    CONVERSATION = auto()


class ContextCategory(ProtocolModel):
    """One high-level slice of the payload sent to the model.

    ``characters`` is the measured size of the slice in the newest model input;
    ``estimated_tokens`` is that share of the API-measured context usage, so the
    categories sum to ``used_tokens`` exactly (largest-remainder rounding). No
    category is reported while the model input is unknown, such as for a session
    reopened before its next model call.
    """

    id: ContextCategoryId
    characters: int = Field(ge=0)
    estimated_tokens: int = Field(ge=0)


class ContextBreakdown(ProtocolModel):
    """What fills the model's context window, for `/context`.

    ``used_tokens`` is the API-reported usage of the last model call (prompt +
    completion). ``measured`` is false, and no estimate is shown, before the
    first call and after a compaction until the next call.
    ``compaction_threshold`` is where auto-compaction triggers, so the window
    above it is the compaction buffer and the rest above ``used_tokens`` is
    free space.
    """

    context_window: int = Field(ge=0)
    compaction_threshold: int = Field(ge=0)
    used_tokens: int = Field(ge=0)
    measured: bool
    total_characters: int = Field(ge=0)
    categories: list[ContextCategory] = Field(default_factory=list)


class SessionContextReadParams(ProtocolModel):
    session_id: str


class SessionContextReadResponse(ProtocolModel):
    breakdown: ContextBreakdown


class SessionScratchpadReadParams(ProtocolModel):
    session_id: str


class ScratchpadFile(ProtocolModel):
    """One note in a session's scratchpad, by its path relative to the scratchpad.

    ``truncated`` is true when ``content`` stops before the end of the file.
    """

    path: str
    content: str = ""
    truncated: bool = False


class SessionScratchpadReadResponse(ProtocolModel):
    """The notes the agent saved in its scratchpad, read without a model call.

    Files are sorted by path. Past the response's size budget, the remaining
    files are left out and counted in ``omitted_files``.
    """

    files: list[ScratchpadFile] = Field(default_factory=list)
    omitted_files: int = Field(default=0, ge=0)


class SessionSuggestPromptParams(ProtocolModel):
    session_id: str


class SessionSuggestPromptResponse(ProtocolModel):
    text: str | None = None


class SessionSideQuestionExchange(ProtocolModel):
    question: str
    answer: str


class SessionSideQuestionParams(ProtocolModel):
    session_id: str
    question: str = Field(min_length=1)
    # The thread's earlier side questions and answers, oldest first.
    previous: list[SessionSideQuestionExchange] = Field(default_factory=list)
    # Set to stream the answer as `session/sideQuestion/delta` notifications naming it.
    request_id: str | None = None


class SessionSideQuestionResponse(ProtocolModel):
    answer: str | None = None


class SessionSideQuestionDeltaParams(ProtocolModel):
    session_id: str
    request_id: str
    # The whole answer written so far: a provider retry can make it shorter.
    text: str


class WorkspacePromptPrepareParams(ProtocolModel):
    session_id: str
    message: str
    title_content: list[ContentBlock] | None = None


class WorkspacePromptPrepareResponse(ProtocolModel):
    prompt: PreparedPrompt


class WorkspaceTrustStatusParams(ProtocolModel):
    cwd: str | None = None


class WorkspaceTrustStatusResponse(ProtocolModel):
    status: WorkspaceTrustStatus
    details: WorkspaceTrustDetails | None = None


class WorkspaceWorktreeListParams(ProtocolModel):
    cwd: str = Field(min_length=1)
    # Off by default because this listing sits on the read path: it resolves
    # the checkout behind every session read and enumerates a project's
    # directories for every session list. The details cost a merge base and a
    # diff per branch plus a second repository open, which only a caller that
    # renders them should pay.
    include_details: bool = False


class WorkspaceGitBranchChanges(ProtocolModel):
    additions: int
    deletions: int


class WorkspaceLinkedWorktree(ProtocolModel):
    name: str
    branch: str
    cwd: str
    root: str
    repo_root: str
    # Absent unless asked for, and null when there is no base to measure
    # against, which is not the same as a branch that has changed nothing.
    branch_changes: WorkspaceGitBranchChanges | None = None


class WorkspaceWorktreeListResponse(ProtocolModel):
    worktrees: list[WorkspaceLinkedWorktree]
    # The branch the main checkout is on. Absent unless details were asked for,
    # and null for a detached one. The worktree entries never name it: this
    # listing reports the linked worktrees, and the main checkout is not one.
    repository_branch: str | None = None
    # Where the position this listing was taken from sits in the main checkout,
    # under the same checks the worktree entries pass. Null when it does not
    # sit there at all -- a subdirectory that exists only on a feature branch
    # has no counterpart. A caller offering the main checkout as a destination
    # must take this rather than joining the root itself, because a path this
    # omits is one a move would refuse.
    repository_cwd: str | None = None
    # The same repository-relative position without requiring it to exist in
    # the main checkout. Used to associate retained sessions with projects;
    # unlike repository_cwd, it is not necessarily a valid move destination.
    repository_mapped_cwd: str | None = None
    # The repository the listing was taken from. Pair with
    # repository_mapped_cwd so a nested repository is not treated as part of
    # a parent project just because its path sits underneath it.
    repository_root: str | None = None


class WorkspaceWorktreePruneParams(ProtocolModel):
    pass


class WorkspaceWorktreePruneResponse(ProtocolModel):
    removed: int


class WorkspaceWorktreeLimitUpdateParams(ProtocolModel):
    limit: int = Field(ge=0, le=100)


class WorkspaceWorktreeLimitUpdateResponse(ProtocolModel):
    limit: int
    failures: list[str] = Field(default_factory=list)


class WorkspaceWorktreeAutoUpdateParams(ProtocolModel):
    auto: bool


class WorkspaceWorktreeAutoUpdateResponse(ProtocolModel):
    auto: bool
    failures: list[str] = Field(default_factory=list)


# No session_id on the wire: the caller is deleting a session that has already
# closed and dropped its holder, and accepting one would let a client name an
# arbitrary holder file to unlink.
class WorkspaceWorktreeRemoveParams(ProtocolModel):
    cwd: str = Field(min_length=1)


# The remove-only extension: `force`/`inspect` are confirm-flow params that
# exist so a client can ask before it discards (ADR 0014).
class WorkspaceWorktreeRemoveConfirmParams(WorkspaceWorktreeRemoveParams):
    # Explicit confirmation to discard uncommitted changes, untracked files,
    # and new commits without saving a snapshot. Absent (the default) keeps the
    # snapshot path, so old clients are unaffected.
    force: bool = False
    # None keeps the server default: delete the branch when Vibe created it.
    delete_branch: bool | None = None
    # Report the outcome a removal would have, without removing anything or
    # releasing holders: the exit flow's "Removing worktree" line asks before
    # it commits, like the CLI's own inspect before its remove. `outcome` is
    # then the would-be outcome ("removed" means a removal now would succeed).
    # Absent (the default) removes, so old clients are unaffected.
    inspect: bool = False


# Spelled out here rather than imported from vibe.core.git.worktree: the protocol
# is the wire contract and must not pull core into the app-server clients.
type WorktreeRemoveOutcome = Literal[
    "removed",
    "kept_dirty",
    "kept_in_use",
    "kept_unmanaged",
    # Distinct from kept_unmanaged: the worktree is Vibe's and the removal
    # itself failed. Collapsing the two would report a failure as "not ours".
    "kept_error",
    "not_found",
]


class WorkspaceWorktreeRemoveResponse(ProtocolModel):
    # A kept worktree is a normal outcome the caller has to render, not a fault,
    # so every case answers with a result rather than a JSON-RPC error.
    outcome: WorktreeRemoveOutcome
    root: str | None = None
    branch: str | None = None
    branch_deleted: bool = False
    reasons: list[str] = Field(default_factory=list)
    # Whether Vibe created the branch, so a caller can prompt before deleting
    # one that existed before the session. Absent when no record was read.
    branch_created: bool | None = None
    # How many other sessions hold the worktree (the asking session's own
    # holder discounted), so a caller can say "in use by N other session(s)".
    # None when there was no claim to count.
    holders: int | None = None


class WorkspaceGitCheckoutsParams(ProtocolModel):
    # Every repository the project links, asked for together, because which one
    # holds the session cannot be decided from any single one. A managed
    # worktree lives outside the repository it belongs to, and a repository
    # linked inside another would otherwise let both claim the session.
    repo_local_paths: list[str]
    # Absent for a session with no working directory, which on a cloud host is
    # every session.
    session_cwd: str | None = None


class WorkspaceGitCheckout(ProtocolModel):
    repo_local_path: str
    # False when the repository could not be read; `message` says why and the
    # rest is absent. Carried rather than raised so one unreadable repository
    # does not cost the answer for the others.
    ok: bool
    # The repository the session is standing in. At most one is.
    is_primary: bool = False
    repo_url: str | None = None
    root: str | None = None
    # Absent when the session sits in the repository's own checkout rather than
    # in one of its worktrees.
    worktree: str | None = None
    branch: str | None = None
    base_branch: str | None = None
    message: str | None = None


class WorkspaceGitCheckoutsResponse(ProtocolModel):
    checkouts: list[WorkspaceGitCheckout] = Field(default_factory=list)


class WorkspaceTrustDecisionParams(ProtocolModel):
    decision: WorkspaceTrustDecision
    cwd: str | None = None
    session_id: str | None = None


class WorkspaceUntrustedConfigParams(ProtocolModel):
    cwd: str | None = None


class WorkspaceUntrustedConfigResponse(ProtocolModel):
    dirs: list[str] = Field(default_factory=list)
    settings_path: str = ""


type TrustFolderState = Literal["trusted", "untrusted", "undecided"]
# Why a folder cannot be trusted: it would trust nearly every project on the machine,
# or it is a projectless session's scratch folder, which is never trusted.
type TrustFolderProblem = Literal["home", "root", "scratch"]


class WorkspaceTrustFoldersListParams(ProtocolModel):
    pass


class WorkspaceTrustFoldersUpdateParams(ProtocolModel):
    # An entry as the list returned it; only stored entries can be edited.
    path: str = Field(min_length=1)
    state: TrustFolderState


class WorkspaceTrustFoldersInspectParams(ProtocolModel):
    # As typed: relative paths resolve against `cwd`, `~` against the home directory.
    path: str
    cwd: str | None = None


class TrustFolderCandidate(ProtocolModel):
    """A folder the typed path offers to trust, and what trusting it would do."""

    # Absolute and resolved: what `workspace/trust/folders/add` stores.
    path: str
    # The field text that selects it, ending in a separator so its children follow.
    value: str
    problem: TrustFolderProblem | None = None
    stored: Literal["trusted", "untrusted"] | None = None
    # The closest trusted ancestor that already covers the folder.
    trusted_by: str | None = None
    # Untrusted entries below the folder, which stay untrusted once it is trusted.
    untrusted_inside: list[str] = Field(default_factory=list)
    untrusted_inside_count: int = 0


class WorkspaceTrustFoldersInspectResponse(ProtocolModel):
    """The folders a typed path offers: itself, then the child folders completing it."""

    # The typed path names no folder; the first candidate is its closest existing parent.
    typed_problem: Literal["missing", "not_directory"] | None = None
    candidates: list[TrustFolderCandidate] = Field(default_factory=list)


class WorkspaceTrustFoldersAddParams(ProtocolModel):
    # A candidate's `path`; relative paths resolve against `cwd`.
    path: str = Field(min_length=1)
    cwd: str | None = None


class WorkspaceTrustFoldersResponse(ProtocolModel):
    """The persisted trust decisions, in the order the trust file stores them."""

    trusted: list[str] = Field(default_factory=list)
    untrusted: list[str] = Field(default_factory=list)
    settings_path: str = ""


type HookEventType = Literal[
    "pre_agent",
    "pre_llm",
    "post_llm",
    "post_agent",
    "pre_tool",
    "post_tool",
    "notification",
    "session_start",
    "session_end",
]
# Where a hooks file sits: an MDM-managed file, a project's `.vibe/hooks.toml`,
# the user's, or a plugin's.
type HookFileScope = Literal[
    "managed", "project", "user", "project_plugin", "user_plugin"
]


class HookEntry(ProtocolModel):
    """One `[[hooks]]` entry, as `hooks.toml` writes it."""

    name: str
    type: HookEventType
    command: str
    match: str | None = None
    timeout: float | None = None
    strict: bool = False
    description: str | None = None


class HookFileView(ProtocolModel):
    """A hooks file a session in `cwd` reads, and the hooks it declares."""

    scope: HookFileScope
    path: str
    exists: bool
    # Echoed back by `hooks/save` and `hooks/delete`: the file as this answer read it.
    version: str
    # False for plugin files, and for a file `/hooks` cannot edit safely.
    editable: bool
    # Why the file cannot be edited, or why some of its hooks do not load.
    problem: str | None = None
    # The plugin that ships the file, for the plugin scopes.
    plugin: str | None = None
    hooks: list[HookEntry] = Field(default_factory=list)


class HooksListParams(ProtocolModel):
    cwd: str | None = None


class HooksSaveParams(ProtocolModel):
    cwd: str | None = None
    # One of the editable files `hooks/list` returned.
    path: str = Field(min_length=1)
    expected_version: str = Field(min_length=1)
    # The entry to replace; absent adds a new one.
    original_name: str | None = None
    hook: HookEntry


class HooksDeleteParams(ProtocolModel):
    cwd: str | None = None
    path: str = Field(min_length=1)
    expected_version: str = Field(min_length=1)
    name: str = Field(min_length=1)


class HooksListResponse(ProtocolModel):
    """Every hooks file a session in `cwd` reads, in the order its hooks run."""

    files: list[HookFileView] = Field(default_factory=list)
    # The cwd's own hooks file, when the folder is not trusted and Vibe ignores it.
    untrusted_project_file: str | None = None


class SetupProviderView(ProtocolModel):
    """The onboarding surface of a resolved provider.

    The six editable fields are everything the wizard reads and mutates. The
    server merges them back onto the full resolved provider on
    ``setup/submit-choices``, so the rest of the provider's settings survive
    the client round trip. ``allow_mistral_api_key_setup`` is a read-only
    server-computed flag sent in ``setup/status`` when the CLI OIDC rollout
    flag is enabled.
    """

    name: str
    api_base: str
    api_key_env_var: str = ""
    browser_auth_base_url: str | None = None
    browser_auth_api_base_url: str | None = None
    browser_auth_allow_origin_rewrite: bool = False
    allow_mistral_api_key_setup: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SetupLogoutParams(ProtocolModel):
    pass


class SetupLogoutResponse(ProtocolModel):
    """Outcome of CLI sign-out (``setup/logout``)."""

    signed_out: bool
    cleared_oidc: bool = False
    cleared_api_key: bool = False
    env_var_still_set: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SetupStatusParams(ProtocolModel):
    # The provider a failed session's handshake named, so the wizard seeds
    # for the provider that actually lacks a key; absent means the server's
    # own active provider.
    provider: str | None = None


class SetupStatusResponse(ProtocolModel):
    """The wizard seed: the server's fully-resolved view (ADR 0009 setup)."""

    provider: SetupProviderView
    console_base_url: str
    vibe_base_url: str
    active_model: str
    theme: str
    supports_browser_sign_in: bool
    oidc_enabled: bool = Field(default=False, exclude_if=lambda value: not value)
    # Server-resolved OIDC flow (``"browser"`` or ``"device"``) when
    # ``oidc_enabled`` is true; omitted (``None``) when OIDC is disabled (or
    # when the flow config is invalid) so legacy wire shapes stay unchanged.
    oidc_flow: Literal["browser", "device"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Whether storing a Mistral API key via `setup/store-credential` is allowed
    # for this connection under the current auth mechanism and rollout flag.
    # Populated when the CLI OIDC rollout flag is enabled (`True` for CLI/ACP
    # connections, persisted API-key mode, or non-SaaS targets; `False` when
    # OIDC blocks non-CLI Mistral SaaS API-key writes); omitted (`None`) when
    # the rollout flag is off so legacy wire shapes remain unchanged.
    allow_mistral_api_key_setup: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The server's view of the key: process env (including the loaded dotenv)
    # first, then the keyring — the ``resolve_api_key`` order.
    has_api_key: bool
    # The server-resolved TLS trust flag (ADR 0015): the fully-resolved
    # effective config, not just the env var and user config.toml.
    enable_system_trust_store: bool = False
    # The administrator-pinned console URL (`VIBE_CUSTOM_CONSOLE_URL`), when
    # set: the wizard locks its sign-in domain to it.
    pinned_console_url: str | None = None
    # The provider's sign-in URLs come from console_base_url, not from the
    # config: the wizard resolves the tenant even when it keeps them.
    sign_in_urls_derived: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    # The Mistral provider `--setup` also offers when the seeded provider has
    # no browser sign-in (a custom provider or local model is active).
    mistral_provider: SetupProviderView | None = None
    # ``sign_in_urls_derived`` for ``mistral_provider``.
    mistral_sign_in_urls_derived: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    # The provider's credential source in use, as ``/status`` reports it
    # (``providerAuth/read``), except for a key setup holds in this process:
    # it is reported as the later store holding the same key, else the next
    # store, never ``process_env``. ``process_env`` means a key in the shell
    # shadows one setup saves.
    active_credential_source: ProviderCredentialSourceKind | None = None
    # The offered Mistral provider's own credential source, so the wizard
    # warns for the provider the user picks, never the seeded one's.
    mistral_active_credential_source: ProviderCredentialSourceKind | None = None


class SetupAuthStatusParams(ProtocolModel):
    pass


class SetupAuthStatusResponse(ProtocolModel):
    """The auth surface the signed-in client reads: the same state assessment
    the CLI's own setup wizard performs, with the pin kept as a separate flag
    so an older client still parses (the extension folds it into one kind).
    """

    authenticated: bool
    auth_state: Literal[
        "signed_out",
        "auth_not_required",
        "os_keyring",
        "vibe_home_env_file",
        "process_env",
        "unsupported_provider",
    ]
    # Optional additive mechanism for authenticated clients (for example,
    # distinguishing a CLI OIDC session from a stored keyring API key while
    # keeping ``authState: "os_keyring"`` backwards-compatible for older builds).
    auth_mechanism: Literal["oidc", "api_key"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sign_out_available: bool
    custom_domain: str | None = None
    custom_domain_locked: bool = False


class SetupSignOutParams(ProtocolModel):
    pass


class SetupStoreCredentialParams(ProtocolModel):
    # The provider name; the server resolves it against its own config so the
    # client never carries credential-adjacent state it does not own.
    provider: str
    api_key: str
    custom_domain: bool = False
    # A session's directory: the provider is then resolved against the config
    # that session sees (organization config, project config), so a key can be
    # stored for a provider only those define. None resolves it against the
    # user's own config, as the onboarding wizard does.
    cwd: str | None = None


class SetupLoadCredentialParams(ProtocolModel):
    """A key another app-server process already stored with
    ``setup/store-credential``: this process holds it in memory (never in its
    environment), so the keyring is not written again; a key the parent
    environment exports keeps priority. Answered with a
    ``SetupStoreCredentialResponse``.
    """

    provider: str
    api_key: str
    cwd: str | None = None


class SetupStoreCredentialResponse(ProtocolModel):
    """The Python key-persist outcome contract — never silent.

    ``completed`` — the key is stored. ``env_var_error`` — the derived env
    var name is empty or invalid; nothing was saved. ``save_error`` — neither the
    keyring nor the ``.env`` fallback could store it, so the server process
    holds the key in memory until it stops (never in its environment).
    ``detail`` carries the env var name or the write error.
    """

    outcome: Literal["completed", "env_var_error", "save_error"]
    detail: str | None = None
    # The connection's bound CLI auth mechanism when this call rebound it
    # (e.g. storing a Mistral API key selects `api_key`); omitted otherwise.
    cli_auth_mechanism: CliAuthMechanism | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The session's environment (the client's on a shared server, else the
    # parent's) exports the very key this call stored, so the shell's copy
    # shadows nothing: the wizard skips its "set in your shell" warning. Only
    # on ``completed``; omitted when false, so an older client still warns.
    same_as_process_env: bool = Field(default=False, exclude_if=lambda value: not value)


class SetupSubmitChoicesParams(ProtocolModel):
    """Fields the wizard may have drifted; absent means "keep the config"."""

    provider: SetupProviderView | None = None
    console_base_url: str | None = None
    vibe_base_url: str | None = None
    # Present only when a theme was selected; presence is the write signal
    # (Python persists /theme on every completed onboarding that selected one).
    theme: str | None = None


class SetupSubmitChoicesResponse(ProtocolModel):
    outcome: Literal["completed", "provider_config_error"]
    failures: list[str] = Field(default_factory=list)


type ProjectLinksResolveRootRejectReason = Literal[
    "not_git",
    "unsupported_remote",
    "nested_unresolvable",
    "no_commits",
    "git_unavailable",
    "disk_root",
]


class ProjectLinksDirectoryGit(ProtocolModel):
    current_branch: str | None
    default_branch: str | None
    github_repo_url: str | None
    has_commits: bool


class ProjectLinksInspectedDirectory(ProtocolModel):
    directory_path: str
    directory_name: str
    git: ProjectLinksDirectoryGit | None


class ProjectLinksResolveRootParams(ProtocolModel):
    root_path: str = Field(min_length=1)


class ProjectLinksResolveRootResponse(ProtocolModel):
    eligible: bool
    reject_reason: ProjectLinksResolveRootRejectReason | None = None
    root: ProjectLinksInspectedDirectory | None = None


class ProjectLinksInspectRootParams(ProtocolModel):
    root_path: str = Field(min_length=1)


class ProjectLinksSavedLink(ProtocolModel):
    # The local project holding the folder, which a cloud project backs.
    project_id: str
    project_name: str


class ProjectLinksInspectRootResponse(ProtocolModel):
    eligible: bool
    reject_reason: ProjectLinksResolveRootRejectReason | None = None
    root: ProjectLinksInspectedDirectory | None = None
    saved_link: ProjectLinksSavedLink | None = None


class ProjectLinksUnlinkParams(ProtocolModel):
    root_path: str = Field(min_length=1)


class ProjectLinksUnlinkResponse(ProtocolModel):
    unlinked: Literal[True]


type LocalProjectCloudState = Literal["requested", "creating", "backed", "retired"]


class LocalProjectCloudOwner(ProtocolModel):
    """The account that made a cloud backing: cloud projects belong to one."""

    organization_id: str = Field(min_length=1)
    workspace_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)


class LocalProjectCloudView(ProtocolModel):
    project_id: str
    state: LocalProjectCloudState
    # None for a backing made before owners were kept, or imported from a folder link.
    owner: LocalProjectCloudOwner | None = None


class LocalProjectView(ProtocolModel):
    id: str
    name: str
    # The first root is the session working folder.
    root_paths: list[str]
    # Whether the working folder's checkout has commits, which a worktree needs.
    has_commits: bool
    created_at: int
    updated_at: int
    cloud: LocalProjectCloudView | None = None
    # The projects merged into this one: their sessions follow it.
    merged_ids: list[str] = Field(default_factory=list)


class ProjectsListParams(ProtocolModel):
    pass


class ProjectsListResponse(ProtocolModel):
    projects: list[LocalProjectView]


class ProjectsCreateParams(ProtocolModel):
    root_path: str = Field(min_length=1)
    # Defaults to the folder name.
    name: str | None = None


class ProjectsLinkParams(ProtocolModel):
    root_path: str = Field(min_length=1)
    cloud_project_id: str = Field(min_length=1)
    # The cloud project's name; ignored when another folder's project already goes by it.
    name: str = Field(min_length=1)
    # The account that links it; omitted by older clients.
    owner: LocalProjectCloudOwner | None = None


class ProjectsRenameParams(ProtocolModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class ProjectsSetRootsParams(ProtocolModel):
    id: str = Field(min_length=1)
    # The first folder becomes the session working folder.
    root_paths: list[str] = Field(min_length=1)


class ProjectsRemoveParams(ProtocolModel):
    id: str = Field(min_length=1)


class ProjectsRetireCloudParams(ProtocolModel):
    # A cloud project that is gone: deleted, or no longer reachable.
    cloud_project_id: str = Field(min_length=1)


class ProjectsSetCloudParams(ProtocolModel):
    id: str = Field(min_length=1)
    cloud_project_id: str = Field(min_length=1)
    # Omitted by older clients.
    owner: LocalProjectCloudOwner | None = None


class ProjectMutationResponse(ProtocolModel):
    project: LocalProjectView


class CommandView(ProtocolModel):
    name: str = Field(min_length=1)
    description: str
    input_hint: str | None = None


class CommandsListParams(ProtocolModel):
    pass


class CommandsListResponse(ProtocolModel):
    commands: list[CommandView]


class GoalGetParams(ProtocolModel):
    session_id: str


class GoalGetResponse(ProtocolModel):
    goal: PublicGoal | None = None


class GoalSetParams(ProtocolModel):
    """Create, replace, or edit the session's goal.

    Without a current goal, or with ``replace``, this creates a new goal. Otherwise
    it edits the current one. An omitted ``token_budget`` or ``cost_budget_usd``
    keeps that budget; an explicit ``null`` removes it.
    """

    session_id: str
    idempotency_key: str | None = None
    expected_goal_id: str | None = None
    expected_revision: int | None = None
    replace: bool = False
    objective: str | None = None
    status: Literal["active", "paused"] | None = None
    token_budget: int | None = None
    cost_budget_usd: float | None = None


class GoalSetResponse(ProtocolModel):
    goal: PublicGoal


class GoalClearParams(ProtocolModel):
    session_id: str
    idempotency_key: str | None = None
    expected_goal_id: str


class GoalClearResponse(ProtocolModel):
    cleared: bool


class RememberedApprovalLifetime(StrEnum):
    SESSION = auto()
    PERMANENT = auto()


class RememberedApproval(ProtocolModel):
    id: str
    lifetime: RememberedApprovalLifetime
    scopes: list[GrantScope]
    tool_name: str
    config_file: str | None = None
    granted_at: int | None = None


class RememberedApprovalsListParams(ProtocolModel):
    session_id: str


class RememberedApprovalsListResponse(ProtocolModel):
    approvals: list[RememberedApproval]


class RememberedApprovalsRevokeParams(ProtocolModel):
    session_id: str
    ids: list[str] | None = Field(default=None, min_length=1)
    lifetime: Literal[RememberedApprovalLifetime.SESSION] | None = None

    @model_validator(mode="after")
    def validate_target(self) -> RememberedApprovalsRevokeParams:
        if (self.ids is None) == (self.lifetime is None):
            raise ValueError("Exactly one of ids or lifetime is required.")
        return self


class RevokeFailureReason(StrEnum):
    CONFIG_WRITE_FAILED = auto()


class RememberedApprovalRevokeFailure(ProtocolModel):
    id: str
    reason: RevokeFailureReason


class RememberedApprovalsRevokeResponse(ProtocolModel):
    revoked: list[str]
    failed: list[RememberedApprovalRevokeFailure]
    approvals: list[RememberedApproval]


class LoopsPreviewParams(ProtocolModel):
    schedule: ScheduledLoopSchedule


class LoopsPreviewResponse(ProtocolModel):
    next_fire_at: float = Field(allow_inf_nan=False)


class LoopsListParams(ProtocolModel):
    session_id: str


class LoopsListResponse(ProtocolModel):
    loops: list[ScheduledLoop]


class LoopsCreateParams(ProtocolModel):
    """Create a loop on the session.

    Clients send `schedule`. Older clients send exactly one of `interval`
    (`30s`, `10m`, `2h`, `1d`) or a five-field `cron` expression in the
    machine's local timezone instead.
    """

    session_id: str
    schedule: ScheduledLoopSchedule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    interval: str | None = None
    cron: str | None = Field(default=None, exclude_if=lambda value: value is None)
    prompt: str

    @model_validator(mode="after")
    def validate_schedule(self) -> LoopsCreateParams:
        if self.schedule is not None:
            if self.interval is not None or self.cron is not None:
                raise ValueError("Send schedule, or interval or cron, not both.")
            return self
        if (self.interval is None) == (self.cron is None):
            raise ValueError("Exactly one of interval or cron is required.")
        return self


class LoopsCreateResponse(ProtocolModel):
    loop: ScheduledLoop


class LoopsUpdateParams(ProtocolModel):
    """Replace a loop's prompt and schedule, keeping its id.

    Clients send `schedule` with the loop as they opened it (`expected_prompt`,
    `expected_schedule`); a loop changed since is a conflict. Older clients send
    `interval` or `cron` strings instead, with no base.
    """

    session_id: str
    loop_id: str
    prompt: str
    schedule: ScheduledLoopSchedule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    expected_prompt: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    expected_schedule: ScheduledLoopSchedule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    interval: str | None = Field(default=None, exclude_if=lambda value: value is None)
    cron: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_schedule(self) -> LoopsUpdateParams:
        if self.interval is not None or self.cron is not None:
            if self.schedule is not None:
                raise ValueError("Send schedule, or interval or cron, not both.")
            if self.interval is not None and self.cron is not None:
                raise ValueError("At most one of interval or cron is allowed.")
            return self
        if (
            self.schedule is None
            or self.expected_prompt is None
            or self.expected_schedule is None
        ):
            raise ValueError(
                "schedule, expectedPrompt and expectedSchedule are required."
            )
        return self


class LoopsUpdateResponse(ProtocolModel):
    loop: ScheduledLoop


class LoopsRunParams(ProtocolModel):
    # Makes the loop due now: it runs once the session is idle, then keeps its
    # schedule.
    session_id: str
    loop_id: str


class LoopsRunResponse(ProtocolModel):
    loop: ScheduledLoop


class LoopsPauseParams(ProtocolModel):
    # Stops the loop from running until it is resumed; it keeps its schedule.
    session_id: str
    loop_id: str


class LoopsPauseResponse(ProtocolModel):
    loop: ScheduledLoop


class LoopsResumeParams(ProtocolModel):
    # Schedules a paused loop's next run from now.
    session_id: str
    loop_id: str


class LoopsResumeResponse(ProtocolModel):
    loop: ScheduledLoop


class LoopsDeleteParams(ProtocolModel):
    session_id: str
    loop_id: str


class LoopsDeleteResponse(ProtocolModel):
    loop: ScheduledLoop


class LoopsClearParams(ProtocolModel):
    session_id: str


class LoopsClearResponse(ProtocolModel):
    count: int


class PublicSubscription(ProtocolModel):
    """What a client may know of a session's subscription: never its ledger."""

    external_key: str
    enabled: bool
    state: Literal["active", "paused", "ended"]
    pause_reason: str | None = None
    archive_on_merge: bool = False
    enabled_by: Literal["default", "user", "agent"] | None = None
    archive_on_merge_by_default: bool = False


class SubscriptionsListParams(ProtocolModel):
    session_id: str


class SubscriptionsListResponse(ProtocolModel):
    # Whether this session can auto-fix its PRs at all: the flags are on and
    # it runs in Vibe Desktop.
    available: bool
    subscriptions: list[PublicSubscription]
    # The session's PRs auto-fix can be turned on for.
    auto_fixable: list[str] = Field(default_factory=list)


class SubscriptionsSetParams(ProtocolModel):
    session_id: str
    external_key: str
    enabled: bool | None = None
    archive_on_merge: bool | None = None

    @model_validator(mode="after")
    def _sets_something(self) -> Self:
        if self.enabled is None and self.archive_on_merge is None:
            raise ValueError("set enabled, archive_on_merge, or both")
        return self


class SubscriptionsSetResponse(ProtocolModel):
    subscription: PublicSubscription


class TelemetryRecordParams(ProtocolModel):
    session_id: str
    name: str
    properties: dict[str, JsonValue] = Field(default_factory=dict)
    correlate_last_request: bool = False


class NarrationSummarizeParams(ProtocolModel):
    session_id: str
    user_message: str
    assistant_text: str
    error: str | None = None
    message_id: str | None = None


class NarrationSummarizeResponse(ProtocolModel):
    summary: str | None = None


class _VoiceCommandParams(ProtocolModel):
    """Every ``voice/*`` request names the session it runs on."""

    session_id: str


class VoiceTranscribeStartParams(_VoiceCommandParams):
    language: str = "en"


class VoiceTranscribeStartResponse(ProtocolModel):
    ok: bool
    error: str | None = None


class VoiceTranscribeStopParams(_VoiceCommandParams): ...


class VoiceTranscribeStopResponse(ProtocolModel):
    ok: bool
    text: str = ""
    error: str | None = None


class VoiceTranscribeCancelParams(_VoiceCommandParams): ...


class VoiceTranscribeCancelResponse(ProtocolModel):
    ok: bool
    error: str | None = None


class VoiceNarrateParams(_VoiceCommandParams):
    user_message: str = ""
    assistant_text: str = ""


class VoiceNarrateResponse(ProtocolModel):
    ok: bool
    error: str | None = None


class VoiceNarrateCancelParams(_VoiceCommandParams): ...


class VoiceNarrateCancelResponse(ProtocolModel):
    ok: bool
    error: str | None = None


class VoiceTranscriptionDeltaParams(ProtocolModel):
    text: str | None = None
    error: str | None = None


class VoiceNarrationPrepParams(ProtocolModel):
    pass


class VoiceNarrationDoneParams(ProtocolModel):
    pass


class VoiceNarrationErrorParams(ProtocolModel):
    error: str


VOICE_TRANSCRIPTION_DELTA_METHOD = "voice/transcriptionDelta"
VOICE_NARRATION_PREP_METHOD = "voice/narrationPrep"
VOICE_NARRATION_DONE_METHOD = "voice/narrationDone"
VOICE_NARRATION_ERROR_METHOD = "voice/narrationError"


class FeedbackShouldShowParams(ProtocolModel):
    session_id: str
    pending_user_messages: int = 0


class FeedbackShouldShowResponse(ProtocolModel):
    show: bool
    snooze_duration_seconds: int | None = None


class FeedbackRecordParams(ProtocolModel):
    session_id: str
    action: Literal["asked", "given", "snoozed"]


class _TurnQueueInputParams(ProtocolModel):
    idempotency_key: str | None = None
    session_id: str
    entries: list[TurnInputEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_entries(self) -> Self:
        validate_turn_input_entries(self.entries)
        return self

    @property
    def input(self) -> list[SessionContentBlock]:
        return [block for entry in self.entries for block in entry.content]

    @property
    def user_entry(self) -> TurnUserInputEntry | None:
        return next(
            (entry for entry in reversed(self.entries) if entry.role == "user"), None
        )

    @property
    def message_entry_id(self) -> str | None:
        user_entry = self.user_entry
        return user_entry.entry_id if user_entry is not None else None


class SessionMessageSender(ProtocolModel):
    session_id: str = Field(min_length=1)
    title: str | None = None


class TurnEnqueueParams(_TurnQueueInputParams):
    # Another session sent it, not the user. `sender` says which; clients send
    # only `sentBySession` to servers that predate `sender`.
    sent_by_session: bool = Field(default=False, exclude_if=lambda value: not value)
    sender: SessionMessageSender | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # For a message from another session; see `SessionPeerSendParams`.
    delivery: PeerDelivery = Field(
        default="start_turn", exclude_if=lambda value: value == "start_turn"
    )
    hops: int = Field(default=1, ge=1, exclude_if=lambda value: value == 1)
    # A session's reply to a turn this one started; the turn it starts sends
    # none back.
    reply: bool = Field(default=False, exclude_if=lambda value: not value)
    # See `SessionPeerSendParams`.
    awaiting_answer: bool = Field(default=False, exclude_if=lambda value: not value)
    report: bool = Field(default=False, exclude_if=lambda value: not value)

    @property
    def from_session(self) -> bool:
        return self.sent_by_session or self.sender is not None

    @model_validator(mode="after")
    def _message_fields_only_from_a_session(self) -> Self:
        if self.from_session:
            return self
        if (
            self.delivery != "start_turn"
            or self.hops != 1
            or self.reply
            or self.awaiting_answer
            or self.report
        ):
            raise ValueError(
                "delivery, hops, reply, awaitingAnswer and report are for a "
                "message from another session"
            )
        return self


class TurnEnqueueResponse(ProtocolModel):
    # For a message from another session that joined the running turn rather
    # than queueing, the id of that message.
    queue_item_id: str
    # Whether it waits behind a running or queued turn, rather than starting
    # at once.
    waits: bool = Field(default=False, exclude_if=lambda value: not value)
    # For a message from another session that started or joined a turn, that
    # turn.
    turn_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class TurnQueueReplaceParams(_TurnQueueInputParams):
    queue_item_id: str


class TurnQueueReplaceResponse(ProtocolModel):
    queue_item_id: str


class _TurnQueueEditParams(ProtocolModel):
    session_id: str
    queue_item_id: str
    edit_id: UUID


class TurnQueueEditStartParams(_TurnQueueEditParams):
    pass


class TurnQueueEditStartResponse(ProtocolModel):
    queue_item_id: str


class TurnQueueEditSaveParams(_TurnQueueEditParams):
    idempotency_key: str
    entries: list[TurnInputEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_entries(self) -> Self:
        validate_turn_input_entries(self.entries)
        return self


class TurnQueueEditSaveResponse(ProtocolModel):
    queue_item_id: str


class TurnQueueEditCancelParams(_TurnQueueEditParams):
    pass


class TurnQueueEditCancelResponse(ProtocolModel):
    pass


class TurnQueueEditAbandonParams(_TurnQueueEditParams):
    pass


class TurnQueueEditAbandonResponse(ProtocolModel):
    pass


class TurnQueueSteerParams(ProtocolModel):
    session_id: str
    queue_item_id: str
    expected_turn_id: str


class TurnQueueSteerResponse(EventWatermarkResponse):
    queue_item_id: str
    turn_id: str


class TurnQueueReadParams(ProtocolModel):
    session_id: str


class TurnQueueReadResponse(ProtocolModel):
    queue: PublicTurnQueue


class TurnQueueRemoveParams(ProtocolModel):
    session_id: str
    queue_item_id: str


class TurnQueueRemoveResponse(ProtocolModel):
    pass


class TurnQueueResumeParams(ProtocolModel):
    session_id: str


class TurnQueueResumeResponse(ProtocolModel):
    pass


def _reconcile_delivery_id(
    delivery_id: str | None, idempotency_key: str | None
) -> str | None:
    if delivery_id is None:
        return idempotency_key
    if not delivery_id.strip():
        raise ValueError("deliveryId must not be empty")
    if idempotency_key is not None and idempotency_key != delivery_id:
        raise ValueError(
            "deliveryId and idempotencyKey must match when both are provided"
        )
    return delivery_id


class TurnStartParams(ProtocolModel):
    idempotency_key: str | None = None
    delivery_id: str | None = None
    expected_runtime_generation: RuntimeGeneration | None = None
    session_id: str
    message: list[ContentBlock]
    injected: bool = False
    client_user_message_id: str | None = None
    auto_title: str | None = None
    user_display_content: UserDisplayContent | None = None
    mention_stats: MentionStats | None = None
    _context_messages: tuple[Any, ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def _validate_delivery_id(self) -> Self:
        self.idempotency_key = _reconcile_delivery_id(
            self.delivery_id, self.idempotency_key
        )
        return self

    @property
    def input(self) -> list[ContentBlock]:
        return self.message

    @property
    def context_messages(self) -> tuple[Any, ...]:
        return self._context_messages

    def with_context_messages(self, context_messages: tuple[Any, ...]) -> Self:
        copied = self.model_copy()
        copied._context_messages = context_messages
        return copied


class TurnStartResponse(EventWatermarkResponse):
    turn: PublicTurn
    delivery_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    runtime_generation: OptionalRuntimeGeneration = None


NOTHING_TO_RETRY_REASON = "nothing_to_retry"


class TurnRetryParams(ProtocolModel):
    idempotency_key: str | None = None
    session_id: str
    expected_turn_id: str
    client_user_message_id: str | None = None
    instructions: str = ""


class TurnRetryResponse(EventWatermarkResponse):
    turn: PublicTurn


class TurnSteerParams(ProtocolModel):
    idempotency_key: str | None = None
    delivery_id: str | None = None
    expected_runtime_generation: RuntimeGeneration | None = None
    session_id: str
    expected_turn_id: str
    message: list[ContentBlock]
    client_user_message_id: str | None = None
    user_display_content: UserDisplayContent | None = None
    inject_invoked_skill: bool = True
    mention_stats: MentionStats | None = None
    _context_messages: tuple[Any, ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def _validate_delivery_id(self) -> Self:
        self.idempotency_key = _reconcile_delivery_id(
            self.delivery_id, self.idempotency_key
        )
        return self

    @property
    def input(self) -> list[ContentBlock]:
        return self.message

    @property
    def context_messages(self) -> tuple[Any, ...]:
        return self._context_messages

    def with_context_messages(self, context_messages: tuple[Any, ...]) -> Self:
        copied = self.model_copy()
        copied._context_messages = context_messages
        return copied


class TurnSteerResponse(EventWatermarkResponse):
    accepted: Literal[True] = True
    turn_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    message_entry_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    delivery_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    runtime_generation: OptionalRuntimeGeneration = None


class TurnInterruptParams(ProtocolModel):
    session_id: str
    expected_turn_id: str


class TurnInterruptResponse(EventWatermarkResponse):
    accepted: Literal[True] = True


class ContextInjectParams(ProtocolModel):
    session_id: str
    input: list[ContentBlock]
    as_message: bool = False
    inject_invoked_skill: bool = False
    client_user_message_id: str | None = None
    mention_stats: MentionStats | None = None


class ContextInjectResponse(ProtocolModel):
    entries: list[PublicHistoryEntry]


class CallbackCallParams(ProtocolModel):
    callback: PublicCallbackEntry


class CallbackCallResponse(ProtocolModel):
    callback_id: str
    accepted: bool = True


SESSION_SPAWN_METHOD = "session/spawn"
"""The server request asking a client that advertised ``sessionSpawn`` to start
a new session of its own and run ``prompt`` in it."""


class SessionSpawnNewWorktree(ProtocolModel):
    kind: Literal["new_worktree"] = "new_worktree"


class SessionSpawnManagedWorktree(ProtocolModel):
    kind: Literal["managed_worktree"] = "managed_worktree"
    path: str = Field(min_length=1)


class SessionSpawnDirectory(ProtocolModel):
    """The parent's directory, which is not a worktree Vibe manages."""

    kind: Literal["directory"] = "directory"
    path: str = Field(min_length=1)


type SessionSpawnCheckout = Annotated[
    SessionSpawnNewWorktree | SessionSpawnManagedWorktree | SessionSpawnDirectory,
    Field(discriminator="kind"),
]


class SessionSpawnParams(ProtocolModel):
    parent_session_id: str
    prompt: str = Field(min_length=1)
    title: str | None = Field(default=None, min_length=1)
    checkout: SessionSpawnCheckout
    # Stable across replays of one tool call.
    idempotency_key: str = Field(min_length=1)
    # The parent's unless the user asked for others; no level means the
    # model's default.
    model: str
    reasoning_effort: str | None = None
    approval_policy: str
    agent: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # The client starts the session with these as `session/start`'s.
    hops: int = Field(default=1, ge=1, exclude_if=lambda value: value == 1)
    # False for a session of its own, which the client does not tie to the
    # caller; left out when True, so a missing value means attached.
    attached: bool = Field(default=True, exclude_if=lambda value: value)


class SessionSpawnResponse(ProtocolModel):
    session_id: str
    title: str | None = None
    # The client's address for the session, opaque to the server.
    url: str | None = None


# The requests the session tools make about other sessions, which the app
# server answers itself; every session id in them is the server's.
type PeerSessionStatus = Literal[
    "working", "idle", "waiting_for_user", "failed", "archived"
]


# How a listed session relates to the session listing it: one it started
# (attached or detached), or the one that started it.
type PeerSessionRelation = Literal["started_by_you", "started_you"]


class SessionPeerListParams(ProtocolModel):
    # Only these sessions, in this order; otherwise the project's other
    # sessions, most recently active first.
    session_ids: list[str] | None = Field(default=None, min_length=1)
    statuses: list[PeerSessionStatus] | None = Field(default=None, min_length=1)
    limit: int = Field(ge=1)
    cursor: str | None = None


def _is_empty(value: object) -> bool:
    return not value


class PeerPullRequest(ProtocolModel):
    url: str
    title: str | None = Field(default=None, exclude_if=_is_empty)
    number: int | None = Field(default=None, exclude_if=_is_empty)
    state: str | None = Field(default=None, exclude_if=_is_empty)
    checks: str | None = Field(default=None, exclude_if=_is_empty)
    review: str | None = Field(default=None, exclude_if=_is_empty)
    merge: str | None = Field(default=None, exclude_if=_is_empty)
    source_branch: str | None = Field(default=None, exclude_if=_is_empty)
    target_branch: str | None = Field(default=None, exclude_if=_is_empty)


class PeerSessionSummary(ProtocolModel):
    """Fields with nothing to say are left out, to keep a listing short."""

    session_id: str
    title: str | None = Field(default=None, exclude_if=_is_empty)
    status: PeerSessionStatus
    # Why it waits on the user, such as an approval.
    status_detail: str | None = Field(default=None, exclude_if=_is_empty)
    url: str | None = Field(default=None, exclude_if=_is_empty)
    updated_at: str | None = Field(default=None, exclude_if=_is_empty)
    cwd: str | None = Field(default=None, exclude_if=_is_empty)
    started_by_session_id: str | None = Field(default=None, exclude_if=_is_empty)
    # Set by the app server, not the client.
    relation: PeerSessionRelation | None = Field(default=None, exclude_if=_is_empty)
    queued_messages: int = Field(default=0, exclude_if=_is_empty)
    # The user has not seen its latest activity.
    is_unseen: bool = Field(default=False, exclude_if=_is_empty)
    pinned_at: str | None = Field(default=None, exclude_if=_is_empty)
    pull_requests: list[PeerPullRequest] = Field(
        default_factory=list, exclude_if=_is_empty
    )


class SessionPeerListResponse(ProtocolModel):
    # Each by the id of the session reached: a /clear may have continued an
    # asked id under another.
    sessions: list[PeerSessionSummary]
    next_cursor: str | None = None
    # Asked for by id, but not a peer in this project: every such id, since
    # the caller takes any other asked id as resolved.
    not_found: list[str] = Field(default_factory=list)
    # Asked for by id, and reaching the caller itself, as its id from before a
    # /clear does.
    caller_ids: list[str] = Field(default_factory=list, exclude_if=_is_empty)
    # Asked for by id with `started_by_me`, but not started by the caller. Set
    # by the app server, not the client.
    not_started_by_you: list[str] = Field(default_factory=list, exclude_if=_is_empty)


class SessionPeerReadParams(ProtocolModel):
    target_session_id: str = Field(min_length=1)
    limit: int = Field(ge=1)
    # The `next_cursor` of the newer page: reads the page before it.
    cursor: str | None = None
    include_tool_calls: bool = False
    max_message_chars: int = Field(ge=1)
    # The `id` of a message an earlier read cut: reads only that message, from
    # `offset`, in place of a page.
    message_id: str | None = None
    offset: int = Field(default=0, ge=0)


class PeerSessionMessage(ProtocolModel):
    role: Literal["user", "assistant", "tool"]
    text: str
    # Set only when `text` was cut: what reads the rest of the message.
    id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    next_offset: int | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SessionPeerReadResponse(ProtocolModel):
    session_id: str
    title: str | None = None
    status: PeerSessionStatus
    # Why it waits on the user, such as an approval.
    status_detail: str | None = None
    url: str | None = None
    queued_messages: int = Field(default=0, ge=0)
    # The user has not seen its latest activity.
    is_unseen: bool = False
    messages: list[PeerSessionMessage]
    # Reads the older messages before these.
    next_cursor: str | None = None


class SessionBotApprovalParams(ProtocolModel):
    """Server-side only: an approval of a session a Vibebot thread started
    opened (``pending``) or closed (``settled``); its bot hears it, to show it
    in the user's inbox and send the answer back.
    """

    # The session's starter, ``vibebot:<bot workflow id>:<thread id>``.
    starter_session_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    callback_id: str = Field(min_length=1)
    state: Literal["pending", "settled"]
    turn_id: str | None = None
    # ``pending`` only: the tool, its input, and why it asks (smart approve).
    tool: str | None = None
    arguments: dict[str, JsonValue] | None = None
    reason: str | None = None


class SessionWaitingForUser(ProtocolModel):
    kind: Literal["question", "approval"]
    summary: str
    tool: str | None = None


class SessionPeerWaitingParams(ProtocolModel):
    """Server-side only: a turn another session is owed a reply for waits on
    the user. A client gets it as a message that owes nothing back.
    """

    target_session_id: str = Field(min_length=1)
    sender: SessionMessageSender
    turn_id: str = Field(min_length=1)
    waiting: SessionWaitingForUser
    hops: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1)


class SessionPeerSendParams(ProtocolModel):
    target_session_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    # Stable across replays of one tool call.
    idempotency_key: str = Field(min_length=1)
    # The calling session, queued with the message as its `sender`.
    sender: SessionMessageSender
    # `queue` never starts a turn on an idle target: the message waits for its
    # next one. Both go on as `session/turn/enqueue` has them.
    delivery: PeerDelivery = "start_turn"
    # Session messages and starts in a row since a user wrote, this one
    # included; the server refuses a send or start past its limit.
    hops: int = Field(default=1, ge=1, exclude_if=lambda value: value == 1)
    # Sent by the server when a turn this session started there ends.
    reply: bool = Field(default=False, exclude_if=lambda value: not value)
    # A reply that asks a question the target must answer before this session
    # can go on.
    awaiting_answer: bool = Field(default=False, exclude_if=lambda value: not value)
    # A message to the session that started this one, outside a turn it is
    # owed: the turn it starts there owes no reply back.
    report: bool = Field(default=False, exclude_if=lambda value: not value)


class SessionPeerSendResponse(ProtocolModel):
    session_id: str
    title: str | None = None
    url: str | None = None
    # Whether the message waits behind turns queued there, or for the next
    # turn of an idle session; one that reaches a running turn or starts one
    # does not.
    queued: bool
    # The session could not be opened to take the message, so it is kept with
    # the session and read by its next turn after it opens again; no turn was
    # started by it.
    stored: bool = Field(default=False, exclude_if=lambda value: not value)
    # Why the session could not be opened, with `stored`: a session that stays
    # unopenable never takes the message, which the user may want to hear of.
    open_error: str | None = Field(default=None, exclude_if=lambda value: value is None)
    target_opening: bool = Field(default=False, exclude_if=lambda value: not value)


class SessionPeerArchiveParams(ProtocolModel):
    session_ids: list[str] = Field(min_length=1)
    # The sessions these started go with them, as with the user's own archive.
    include_started_sessions: bool = Field(
        default=False, exclude_if=lambda value: not value
    )


class PeerSessionArchived(ProtocolModel):
    session_id: str
    title: str | None = Field(default=None, exclude_if=_is_empty)


class PeerSessionNotArchived(ProtocolModel):
    session_id: str
    error: str


class SessionPeerArchiveResponse(ProtocolModel):
    archived: list[PeerSessionArchived]
    failed: list[PeerSessionNotArchived] = Field(default_factory=list)


class SessionPeerRestoreParams(ProtocolModel):
    session_ids: list[str] = Field(min_length=1)


class PeerSessionRestored(ProtocolModel):
    session_id: str
    title: str | None = Field(default=None, exclude_if=_is_empty)


class PeerSessionNotRestored(ProtocolModel):
    session_id: str
    error: str


class SessionPeerRestoreResponse(ProtocolModel):
    restored: list[PeerSessionRestored]
    failed: list[PeerSessionNotRestored] = Field(default_factory=list)


PEER_SESSION_TITLE_MAX_LENGTH: Final = 255
# ECMA-262 WhiteSpace + LineTerminator, matching Desktop's
# UpdateSessionInputSchema.trim(), rather than Python's broader str.strip().
_ECMASCRIPT_TRIM_CHARACTERS: Final = (
    "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def _trim_peer_title(value: object) -> object:
    if not isinstance(value, str):
        return value
    return value.strip(_ECMASCRIPT_TRIM_CHARACTERS)


def _validate_peer_title_length(title: str) -> str:
    # Desktop's existing title contract counts JavaScript UTF-16 code units.
    if (
        len(title.encode("utf-16-le", errors="surrogatepass")) // 2
        > PEER_SESSION_TITLE_MAX_LENGTH
    ):
        raise ValueError(
            f"Session title must be at most {PEER_SESSION_TITLE_MAX_LENGTH} UTF-16 code units"
        )
    return title


type PeerSessionTitle = Annotated[
    str,
    StringConstraints(min_length=1, max_length=PEER_SESSION_TITLE_MAX_LENGTH),
    BeforeValidator(_trim_peer_title),
    AfterValidator(_validate_peer_title_length),
]


class SessionPeerRenameParams(ProtocolModel):
    session_id: str
    title: PeerSessionTitle


class SessionPeerRenameResponse(ProtocolModel):
    session_id: str
    title: str
    url: str | None = None


class SessionPeerMarkSeenParams(ProtocolModel):
    session_ids: list[str] = Field(min_length=1)


class PeerSessionMarkedSeen(ProtocolModel):
    session_id: str
    title: str | None = Field(default=None, exclude_if=_is_empty)


class PeerSessionNotMarkedSeen(ProtocolModel):
    session_id: str
    error: str


class SessionPeerMarkSeenResponse(ProtocolModel):
    marked: list[PeerSessionMarkedSeen]
    failed: list[PeerSessionNotMarkedSeen] = Field(default_factory=list)


class SessionPeerPinParams(ProtocolModel):
    session_ids: list[str] = Field(min_length=1)
    pinned: bool


class PeerSessionPinned(ProtocolModel):
    session_id: str
    title: str | None = Field(default=None, exclude_if=_is_empty)
    pinned_at: str | None = None


class PeerSessionNotPinned(ProtocolModel):
    session_id: str
    error: str


class SessionPeerPinResponse(ProtocolModel):
    sessions: list[PeerSessionPinned]
    failed: list[PeerSessionNotPinned] = Field(default_factory=list)


class CallbackResultError(ProtocolModel):
    message: str
    code: str | None = None
    details: JsonValue = None


class CallbackResult(ProtocolModel):
    callback_id: str
    output: JsonValue = None
    error: CallbackResultError | None = None


class CallbackResultParams(ProtocolModel):
    session_id: str
    result: CallbackResult

    @property
    def callback_id(self) -> str:
        return self.result.callback_id


class CallbackResultResponse(EventWatermarkResponse):
    accepted: Literal[True] = True
    # What the answer remembered, as the remembered-approvals list shows it.
    remembered: RememberedApproval | None = None


class SessionHistoryClearParams(ProtocolModel):
    session_id: str


class SessionHistoryClearResponse(ProtocolModel):
    state: PublicSessionState
    session_log: SessionLogSummary


class SessionCompactParams(ProtocolModel):
    session_id: str
    extra_instructions: str = ""


class SessionCompactResponse(ProtocolModel):
    summary: str
    state: PublicSessionState
    session_log: SessionLogSummary


class EventNotificationParams(ProtocolModel):
    event_id: int = Field(ge=0, strict=True)
    session_id: str
    emitted_at: int


class HistoryEntryAddedParams(EventNotificationParams):
    turn_id: str | None = None
    entry: PublicHistoryEntry


class HistoryEntryUpdatedParams(EventNotificationParams):
    turn_id: str | None = None
    entry_id: str
    patch: list[JsonPatchOperation]


class SessionSnapshotParams(EventNotificationParams):
    state: PublicSessionState


class SessionHandoffParams(EventNotificationParams):
    old_session_id: str
    state: PublicSessionState
    session_log: SessionLogSummary


class SessionCompactedParams(SessionHandoffParams):
    summary_length: int = Field(ge=0)


class SessionContextClearedParams(SessionHandoffParams):
    pass


class SessionUpdatedParams(EventNotificationParams):
    patch: list[JsonPatchOperation]


class TurnQueueUpdatedParams(EventNotificationParams):
    queue: PublicTurnQueue


class TurnStartedParams(EventNotificationParams):
    turn: PublicTurn


class TurnSteeredParams(EventNotificationParams):
    turn_id: str
    message_entry_id: str
    delivery_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class TurnCompletedParams(EventNotificationParams):
    turn: PublicTurn


class StatsUpdatedParams(EventNotificationParams):
    stats: AgentStatsSnapshot
    context_window: int


class ChildSessionUpdatedParams(EventNotificationParams):
    child_session: PublicChildSession


class ArtifactCreatedParams(EventNotificationParams):
    artifact: PublicSessionArtifact


class ArtifactUpdatedParams(EventNotificationParams):
    artifact: PublicSessionArtifact


class ArtifactDismissedParams(EventNotificationParams):
    artifact: PublicSessionArtifact


class SubscriptionsUpdatedParams(EventNotificationParams):
    available: bool
    subscriptions: list[PublicSubscription]
    archived_after_merge: bool = False
    auto_fixable: list[str] = Field(default_factory=list)


class SubscriptionsAttentionParams(EventNotificationParams):
    """A session that is not loaded has subscription events to handle: the
    client should open it so it can deliver them.
    """


class Notification(ProtocolModel):
    jsonrpc: Literal["2.0"] = "2.0"
    method: str
    params: dict[str, JsonValue]


class ServerRequest(ProtocolModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: StrictInt | StrictStr
    method: str
    params: dict[str, JsonValue]


class ProtocolErrorCode(StrEnum):
    INVALID_REQUEST = auto()
    INVALID_PARAMS = auto()
    NOT_INITIALIZED = auto()
    NOT_FOUND = auto()
    CONFLICT = auto()
    STALE_TURN = auto()
    STALE_RUNTIME_GENERATION = auto()
    NOT_STEERABLE = auto()
    CALLBACK_CLOSED = auto()
    COMPACTION_FAILED = auto()
    UNAUTHORIZED = auto()
    FORBIDDEN = auto()
    METHOD_NOT_FOUND = auto()
    NOT_IMPLEMENTED = auto()
    STALE_CURSOR = auto()
    INTERNAL_ERROR = auto()


class InvalidParamsIssue(ProtocolModel):
    path: list[str | int]
    message: str


class InvalidParamsData(ProtocolModel):
    error_count: int
    issues: list[InvalidParamsIssue]


class ProtocolError(ProtocolModel):
    code: ProtocolErrorCode
    message: str
    data: JsonValue = None


def format_invalid_params_issues(data: JsonValue) -> str | None:
    """Render the field-level detail carried by an INVALID_PARAMS error.

    The useful part of a validation rejection — which field failed and why —
    travels in ``ProtocolError.data`` as an :class:`InvalidParamsData` payload.
    Returns a single-line summary like ``field.path: reason; ...`` or ``None``
    when the data does not carry any issues.
    """
    if not isinstance(data, dict):
        return None
    issues = data.get("issues")
    if not isinstance(issues, list) or not issues:
        return None
    parts: list[str] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        path = issue.get("path")
        location = (
            ".".join(str(segment) for segment in path)
            if isinstance(path, list) and path
            else "<root>"
        )
        message = issue.get("message")
        parts.append(f"{location}: {message}" if message else location)
    if not parts:
        return None
    return "; ".join(parts)


def _render_protocol_error(error: ProtocolError) -> str:
    detail = format_invalid_params_issues(error.data)
    if detail is None:
        return error.message
    return f"{error.message} ({detail})"


class AppServerResponseError(RuntimeError):
    def __init__(self, error: ProtocolError) -> None:
        self.error = error
        super().__init__(_render_protocol_error(error))


class JsonRpcProtocolError(RuntimeError):
    pass


class JsonRpcSuccessResponse(ProtocolModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: StrictInt | StrictStr
    result: dict[str, JsonValue]


class JsonRpcErrorResponse(ProtocolModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: StrictInt | StrictStr
    error: ProtocolError


type JsonRpcEnvelope = (
    Notification | ServerRequest | JsonRpcSuccessResponse | JsonRpcErrorResponse
)


@cache
def _json_rpc_envelope_adapter() -> TypeAdapter[JsonRpcEnvelope]:
    return TypeAdapter(JsonRpcEnvelope)


def validate_json_rpc_envelope(value: object) -> JsonRpcEnvelope:
    return _json_rpc_envelope_adapter().validate_python(
        value, by_alias=True, by_name=False
    )


def protocol_value(value: ProtocolModel | dict[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, ProtocolModel):
        return value.model_dump(mode="json", by_alias=True)
    return value


def validate_callback_acknowledgement(
    callback_id: str, response: CallbackCallResponse
) -> CallbackCallResponse:
    if callback_id != response.callback_id:
        raise ValueError("Callback acknowledgement does not match the request")
    return response
