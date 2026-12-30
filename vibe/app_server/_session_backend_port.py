from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import JsonValue

if TYPE_CHECKING:
    from vibe.setup.auth._oidc_migration import OidcMigrationEligibility

from vibe.app_server._config_errors import UserConfigError
from vibe.app_server._dispatch import DispatchResult
from vibe.app_server._model import ProtocolModel
from vibe.app_server.events import AppServerEvent
from vibe.app_server.models import (
    BlockedSessionStatus,
    PublicCallbackEntry,
    PublicSessionState,
    PublicSessionStatus,
    RunningSessionStatus,
    SessionLogSummary,
)
from vibe.app_server.protocol import (
    AgentConfig,
    AgentSwitchParams,
    ApprovalPolicySwitchParams,
    ArtifactsListParams,
    ArtifactsListResponse,
    ArtifactsMarkViewedParams,
    ArtifactsRunActionParams,
    ArtifactsRunActionResponse,
    ArtifactsSyncParams,
    CallbackResultError,
    CallbackResultParams,
    CallbackResultResponse,
    ConfigMutationResponse,
    ConfigReadParams,
    ConfigReadResponse,
    ConfigReloadParams,
    ConfigWriteParams,
    ConfigWriteResponse,
    ContextInjectParams,
    ContextInjectResponse,
    EmptyResponse,
    EventNotificationParams,
    ModelConfigWriteParams,
    ProtocolErrorCode,
    RuntimeMutationResponse,
    RuntimeUpdatedParams,
    SessionArchiveParams,
    SessionArchiveResponse,
    SessionCompactParams,
    SessionCompactResponse,
    SessionContinueParams,
    SessionDeleteParams,
    SessionForkParams,
    SessionForkResponse,
    SessionHistoryClearParams,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionLeaseHolder,
    SessionListParams,
    SessionListResponse,
    SessionMarkAsSeenParams,
    SessionMarkAsUnseenParams,
    SessionMoveParams,
    SessionMoveResponse,
    SessionPinParams,
    SessionPinResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionResumeParams,
    SessionRewindParams,
    SessionRewindResponse,
    SessionSettingsUpdateParams,
    SessionStartParams,
    SessionTitleUpdateParams,
    SessionTitleUpdateResponse,
    SubscriptionsListParams,
    SubscriptionsListResponse,
    SubscriptionsSetParams,
    SubscriptionsSetResponse,
    TurnEnqueueParams,
    TurnEnqueueResponse,
    TurnInterruptParams,
    TurnInterruptResponse,
    TurnQueueEditAbandonParams,
    TurnQueueEditAbandonResponse,
    TurnQueueEditCancelParams,
    TurnQueueEditCancelResponse,
    TurnQueueEditSaveParams,
    TurnQueueEditSaveResponse,
    TurnQueueEditStartParams,
    TurnQueueEditStartResponse,
    TurnQueueReadParams,
    TurnQueueReadResponse,
    TurnQueueRemoveParams,
    TurnQueueRemoveResponse,
    TurnQueueReplaceParams,
    TurnQueueReplaceResponse,
    TurnQueueResumeParams,
    TurnQueueResumeResponse,
    TurnQueueSteerParams,
    TurnQueueSteerResponse,
    TurnRetryParams,
    TurnRetryResponse,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
    TurnSteerResponse,
)
from vibe.core.trusted_folders import TrustedFoldersManager

type SessionBackendKind = Literal["legacy", "unified"]
type MCPAuthorizationReason = Literal["missing", "expired", "rejected", "invalid"]
type ConnectorAuthAction = Literal[
    "none", "oauth", "credentials_setup", "no_auth_connect", "unknown"
]
type MCPCatalogOwner = Literal["config", "plugin"]


@dataclass(frozen=True, slots=True)
class MCPAuthorizationRef:
    server_name: str
    server_fingerprint: str
    kind: Literal["none", "static", "oauth"]
    descriptor_revision: str
    # Two catalogs share one name namespace, so the name alone is ambiguous.
    # Carried rather than inferred: resolving a plugin's reference against a
    # configured server would hand the plugin that server's credentials.
    owner: MCPCatalogOwner = "config"
    principal_scope: str = ""


@dataclass(frozen=True, slots=True)
class MCPAuthorizationSnapshot:
    headers: Mapping[str, str]
    connection_revision: str
    descriptor_revision: str
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MCPAuthorizationRequired:
    reason: MCPAuthorizationReason
    descriptor_revision: str
    observed_connection_revision: str | None = None


type MCPAuthorizationResult = MCPAuthorizationSnapshot | MCPAuthorizationRequired


class MCPAuthorizationProvider(Protocol):
    async def resolve(
        self, reference: MCPAuthorizationRef
    ) -> MCPAuthorizationResult: ...

    async def reject(
        self,
        reference: MCPAuthorizationRef,
        *,
        observed_connection_revision: str,
        reason: Literal["http_unauthorized", "mcp_unauthorized"],
    ) -> MCPAuthorizationResult: ...


@dataclass(frozen=True, slots=True)
class ResolvedMCPServerConfig:
    name: str
    transport: Literal["http", "streamable-http", "stdio"]
    url: str | None
    command: str | None
    args: tuple[str, ...]
    cwd: Path | None
    env: Mapping[str, str]
    authorization: MCPAuthorizationRef
    prompt: str | None
    startup_timeout_s: float
    tool_timeout_s: float
    sampling_enabled: bool
    disabled: bool
    disabled_tools: frozenset[str]
    # The trusted project whose config declares the server, if one does.
    project_root: Path | None = None
    # A server of a project plugin: plugin-owned for its credentials, but its
    # app's origin is its server's, like a config server's.
    project_plugin: bool = False


@dataclass(frozen=True, slots=True)
class ResolvedMCPCatalog:
    revision: str
    servers: tuple[ResolvedMCPServerConfig, ...]


@dataclass(frozen=True, slots=True)
class ResolvedConnectorTool:
    raw_name: str
    description: str | None
    input_schema: Mapping[str, JsonValue]
    # The MCP App (`ui://` resource) that renders this tool's result.
    ui_resource_uri: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedConnector:
    raw_id: str
    alias: str
    display_name: str
    ready: bool
    auth_action: ConnectorAuthAction
    tools: tuple[ResolvedConnectorTool, ...]
    diagnostics: tuple[str, ...] = ()
    is_builtin: bool = False


@dataclass(frozen=True, slots=True)
class ResolvedConnectorCatalog:
    """Nested schemas (`input_schema`) are shared between sessions and must be treated as read-only."""

    provider_fingerprint: str
    revision: str
    connectors: tuple[ResolvedConnector, ...]


@dataclass(frozen=True, slots=True)
class ResolvedConnectorSetting:
    alias: str
    disabled: bool
    disabled_tools: frozenset[str]


@dataclass(frozen=True, slots=True)
class ResolvedConnectorSelection:
    selection_revision: str
    enable_connectors: bool
    implicit_source_enabled: bool
    connector_settings: tuple[ResolvedConnectorSetting, ...]
    enabled_tools: tuple[str, ...]
    disabled_tools: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SessionConnectorToolDescriptor:
    raw_name: str
    description: str | None
    enabled: bool
    display_name: str


@dataclass(frozen=True, slots=True)
class SessionConnectorSourceState:
    raw_id: str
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
    tools: tuple[SessionConnectorToolDescriptor, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SessionConnectorState:
    accepted_catalog_revision: str
    accepted_selection_revision: str
    route_revision: str
    sources: tuple[SessionConnectorSourceState, ...]
    discovery_errors: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class ConnectorAuthRequest:
    session_id: str
    raw_connector_id: str
    alias: str
    accepted_catalog_revision: str
    action: ConnectorAuthAction
    reason: Literal["needs_auth", "needs_setup", "gateway_rejected"]


@dataclass(frozen=True, slots=True)
class ConnectorConnectRequest:
    session_id: str
    raw_connector_id: str
    alias: str
    display_name: str


@runtime_checkable
class SessionConnectorControl(Protocol):
    async def read_connectors(self) -> SessionConnectorState: ...

    def accepted_connector_catalog(self) -> ResolvedConnectorCatalog | None: ...

    async def reconfigure_connectors(
        self,
        catalog: ResolvedConnectorCatalog,
        selection: ResolvedConnectorSelection,
        *,
        force: bool,
    ) -> SessionConnectorState: ...

    async def suspend_connectors(
        self,
        *,
        name: str,
        tool_name: str | None,
        reason: Literal["disable", "replace", "gateway_rejected"],
    ) -> SessionConnectorState: ...

    async def request_connector_auth(self, *, alias: str) -> ConnectorAuthRequest: ...

    async def request_connector_connect(
        self, *, alias: str
    ) -> ConnectorConnectRequest: ...


@dataclass(frozen=True, slots=True)
class SessionMCPToolDescriptor:
    remote_name: str
    description: str
    enabled: bool
    display_name: str


@dataclass(frozen=True, slots=True)
class SessionMCPSourceState:
    name: str
    transport: Literal["http", "streamable-http", "stdio"]
    status: Literal["disabled", "enabled", "connected", "needs_auth", "unavailable"]
    tools: tuple[SessionMCPToolDescriptor, ...] = ()
    descriptor_revision: str = ""
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SessionMCPState:
    catalog_revision: str
    route_revision: str
    sources: tuple[SessionMCPSourceState, ...]
    discovery_errors: Mapping[str, str]


@runtime_checkable
class SessionMCPControl(Protocol):
    async def read_mcp(self) -> SessionMCPState: ...

    async def reconfigure_mcp(
        self, configuration: ResolvedMCPCatalog, *, force_remote_discovery: bool
    ) -> SessionMCPState: ...

    async def authorization_changed(
        self, *, name: str, descriptor_revision: str
    ) -> SessionMCPState: ...

    async def suspend_mcp(
        self,
        *,
        name: str,
        tool_name: str | None,
        reason: Literal["logout", "remove", "disable", "replace"],
    ) -> SessionMCPState: ...


# The ``harnessCode`` of the error a request naming no stored session answers.
SESSION_NOT_FOUND = "session_not_found"


class SessionBackendError(Exception):
    def __init__(
        self,
        code: ProtocolErrorCode,
        message: str,
        data: JsonValue = None,
        *,
        after_response: Callable[[], None] | None = None,
        on_response_abandoned: Callable[[], None] | None = None,
        expected: bool = False,
    ) -> None:
        self.code = code
        self.data = data
        self.after_response = after_response
        self.on_response_abandoned = on_response_abandoned
        # A refusal or run outcome the client explains to the user, never a Vibe bug.
        self.expected = expected
        super().__init__(message)

    @classmethod
    def configuration(cls, problem: object) -> SessionBackendError:
        """A config the user can fix, which clients show as a configuration
        error rather than as a failed request. ``problem`` says what to fix.
        """
        return cls(
            ProtocolErrorCode.INVALID_PARAMS,
            f"Cannot load the Vibe config. {problem}",
            {"kind": "configuration"},
        )

    @classmethod
    def user_config(cls, error: UserConfigError) -> SessionBackendError:
        """The request failure for a config the user can fix."""
        return cls(error.code, error.message, error.data)


@dataclass(frozen=True, slots=True)
class SessionBackendEvent:
    event: AppServerEvent
    method: str | None = None
    params: ProtocolModel | None = None
    session_id: str | None = None
    event_id: int | None = None
    # An event of one of the root's child sessions, numbered on that child's own
    # sequence. Only clients that declared `childSessionEvents` receive it.
    child_session: bool = False


@dataclass(frozen=True, slots=True)
class SessionEventSubscription:
    snapshot: SessionReadResponse
    events: AsyncIterator[SessionBackendEvent]


@dataclass(frozen=True, slots=True)
class SessionForkResult:
    response: SessionForkResponse
    backend: SessionBackend | None
    after_response: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class SessionLifecycleResult:
    """Result of a session lifecycle operation (start, resume, continue).

    Carries the activated backend plus an optional deferred action to run
    after the RPC response is sent. The server calls ``after_response()``
    once the client has received the result, so long-running post-activation
    work (e.g. awaiting deferred init) does not block the response.
    """

    backend: SessionBackend
    after_response: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class SessionHistoryClearResult:
    backend: SessionBackend
    state: PublicSessionState
    session_log: SessionLogSummary
    after_response: Callable[[], None] | None = None
    # Run if the server fails to adopt ``backend``: the source session goes on.
    on_failure: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class SessionRewindForkResult:
    """A rewind that lands on a new session, leaving the source untouched."""

    backend: SessionBackend
    response: SessionRewindResponse
    after_response: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class SessionBackendResult[ResponseT: ProtocolModel]:
    response: ResponseT
    after_response: Callable[[], None] | None = None
    on_response_abandoned: Callable[[], None] | None = None
    runtime_updated: bool = False
    events_flushed: bool = False


class SessionBackend(Protocol):
    @property
    def session_id(self) -> str: ...

    async def read(self, params: SessionReadParams) -> SessionReadResponse: ...

    async def subscribe(
        self, params: SessionReadParams
    ) -> SessionEventSubscription: ...

    def guard_request(self) -> None: ...

    async def switch_agent(
        self, params: AgentSwitchParams
    ) -> SessionBackendResult[RuntimeMutationResponse]: ...

    async def switch_approval_policy(
        self, params: ApprovalPolicySwitchParams
    ) -> SessionBackendResult[RuntimeMutationResponse]: ...

    async def update_settings(
        self, params: SessionSettingsUpdateParams
    ) -> SessionBackendResult[EmptyResponse]: ...

    async def write_config(
        self, params: ConfigWriteParams
    ) -> SessionBackendResult[ConfigWriteResponse]: ...

    async def write_model_config(
        self, params: ModelConfigWriteParams
    ) -> SessionBackendResult[ConfigWriteResponse]: ...

    async def reload_config(
        self, params: ConfigReloadParams
    ) -> SessionBackendResult[ConfigMutationResponse]: ...

    async def start_turn(
        self, params: TurnStartParams
    ) -> SessionBackendResult[TurnStartResponse]: ...

    async def enqueue_turn(
        self, params: TurnEnqueueParams
    ) -> SessionBackendResult[TurnEnqueueResponse]: ...

    async def read_turn_queue(
        self, params: TurnQueueReadParams
    ) -> SessionBackendResult[TurnQueueReadResponse]: ...

    async def remove_queued_turn(
        self, params: TurnQueueRemoveParams
    ) -> SessionBackendResult[TurnQueueRemoveResponse]: ...

    async def replace_queued_turn(
        self, params: TurnQueueReplaceParams
    ) -> SessionBackendResult[TurnQueueReplaceResponse]: ...

    async def resume_turn_queue(
        self, params: TurnQueueResumeParams
    ) -> SessionBackendResult[TurnQueueResumeResponse]: ...

    async def steer_turn(
        self, params: TurnSteerParams
    ) -> SessionBackendResult[TurnSteerResponse]: ...

    async def retry_turn(
        self, params: TurnRetryParams
    ) -> SessionBackendResult[TurnRetryResponse]: ...

    async def interrupt_turn(
        self, params: TurnInterruptParams
    ) -> SessionBackendResult[TurnInterruptResponse]: ...

    async def inject_context(
        self, params: ContextInjectParams
    ) -> SessionBackendResult[ContextInjectResponse]: ...

    async def respond_to_callback(
        self, params: CallbackResultParams
    ) -> SessionBackendResult[CallbackResultResponse]: ...

    async def compact(
        self, params: SessionCompactParams
    ) -> SessionBackendResult[SessionCompactResponse]: ...

    async def shutdown(self) -> None: ...


@runtime_checkable
class SessionBackendQueuedTurnEditing(Protocol):
    """Optional hold-and-replace lifecycle for editing an accepted queued Turn."""

    async def start_queued_turn_edit(
        self, params: TurnQueueEditStartParams
    ) -> SessionBackendResult[TurnQueueEditStartResponse]: ...

    async def save_queued_turn_edit(
        self, params: TurnQueueEditSaveParams
    ) -> SessionBackendResult[TurnQueueEditSaveResponse]: ...

    async def cancel_queued_turn_edit(
        self, params: TurnQueueEditCancelParams
    ) -> SessionBackendResult[TurnQueueEditCancelResponse]: ...

    async def abandon_queued_turn_edit(
        self, params: TurnQueueEditAbandonParams
    ) -> SessionBackendResult[TurnQueueEditAbandonResponse]: ...

    async def abandon_active_queued_turn_edit(self) -> None: ...


@runtime_checkable
class SessionBackendQueuedTurnSteering(Protocol):
    """Optional atomic transfer of an accepted queued Turn into the active Turn."""

    async def steer_queued_turn(
        self, params: TurnQueueSteerParams
    ) -> SessionBackendResult[TurnQueueSteerResponse]: ...


@runtime_checkable
class SessionBackendWorktreeTrust(Protocol):
    """The selected live session policy for Git-only worktree cleanup."""

    @property
    def worktree_trust_store(self) -> TrustedFoldersManager: ...


@runtime_checkable
class SessionBackendExtension(Protocol):
    """Optional Vibe Host operations outside the shared session surface."""

    async def dispatch_extension(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult: ...


@runtime_checkable
class SessionBackendNotificationSink(Protocol):
    """Optional bridge for adapters whose events originate in the Vibe Host."""

    async def publish_notification(
        self, method: str, params: ProtocolModel
    ) -> bool: ...


@runtime_checkable
class SessionBackendCallbackSink(Protocol):
    """Optional bridge for callbacks originating in the Vibe Host."""

    async def publish_callback(self, callback: PublicCallbackEntry) -> bool: ...


@runtime_checkable
class SessionBackendEventDrain(Protocol):
    """Optional ordering barrier for events bridged through the Vibe Host."""

    async def flush_events(self) -> None: ...


@runtime_checkable
class SessionBackendRuntimeView(Protocol):
    """Optional Vibe projection used for runtime-updated notifications."""

    def runtime_updated_params(self) -> RuntimeUpdatedParams: ...


@runtime_checkable
class SessionBackendOpenCallbacks(Protocol):
    """Optional access to open callbacks owned by a backend."""

    async def read_open_callbacks(self) -> list[PublicCallbackEntry]: ...

    async def reject_callback_delivery(
        self, session_id: str, callback_id: str, error: CallbackResultError
    ) -> None: ...


@runtime_checkable
class SessionBackendCompactionWork(Protocol):
    """A manual compaction keeps its session open without a running turn."""

    @property
    def compacting(self) -> bool: ...

    async def abandon_compaction_reply(self) -> None:
        """Release updates waiting for a disconnected writer, not the work."""
        ...


@runtime_checkable
class SessionBackendOwnIds(Protocol):
    """Optional: the ids a session goes by, its own and those it had before a
    `/clear` gave it a new one.
    """

    @property
    def own_session_ids(self) -> frozenset[str]: ...


@runtime_checkable
class SessionBackendTurnWork(Protocol):
    """Optional report that a turn runs, waits, is queued or still settles."""

    @property
    def has_turn_work(self) -> bool: ...


@runtime_checkable
class SessionBackendRuntimeGeneration(Protocol):
    """Opaque per-attachment runtime generation token stamped when a session opens."""

    @property
    def runtime_generation(self) -> str | None: ...


type OwnTurnStatus = Literal["running", "waiting_for_user", "none"]


@dataclass(frozen=True, slots=True)
class TurnFacts:
    """What a read reports of a session's turn, without its history."""

    is_root: bool
    # Title, else preview.
    title: str | None
    status: OwnTurnStatus
    has_turn_work: bool
    # The strongest of the subagents' statuses in a read: ``waiting_for_user``
    # when one waits, else ``running`` when one runs.
    subagent_status: OwnTurnStatus


def own_turn_status(status: PublicSessionStatus) -> OwnTurnStatus:
    match status:
        case BlockedSessionStatus():
            return "waiting_for_user"
        case RunningSessionStatus():
            return "running"
        case _:
            return "none"


def strongest_turn_status(statuses: Iterable[OwnTurnStatus]) -> OwnTurnStatus:
    """``waiting_for_user`` over ``running`` over ``none``."""
    found = set(statuses)
    if "waiting_for_user" in found:
        return "waiting_for_user"
    if "running" in found:
        return "running"
    return "none"


def waits_for_user(facts: TurnFacts) -> bool:
    """Whether the session's turn, or a subagent's, waits for an answer from
    the user: an approval or a question.
    """
    return "waiting_for_user" in {facts.status, facts.subagent_status}


def status_runs(status: PublicSessionStatus) -> bool:
    return own_turn_status(status) != "none"


@runtime_checkable
class SessionBackendTurnFacts(Protocol):
    """Optional report of the session's turn from memory, with no read."""

    def turn_facts(self) -> TurnFacts | None:
        """None when only a read can tell."""
        ...


@runtime_checkable
class SessionBackendTreeTurnWork(Protocol):
    """Optional report of turn work in the session or in a subagent under it,
    including one a resume has yet to reopen.
    """

    @property
    def has_tree_turn_work(self) -> bool: ...


@runtime_checkable
class SessionBackendCutSource(SessionBackendTreeTurnWork, Protocol):
    @property
    def session_id(self) -> str: ...

    @property
    def cwd(self) -> str | None: ...

    @property
    def saved_store(self) -> Path | None: ...

    @property
    def ended_left_turn(self) -> bool: ...


@runtime_checkable
class SessionBackendSubscriptionWork(Protocol):
    """Optional report that a subscription evaluation is on its way to a turn."""

    @property
    def has_subscription_work(self) -> bool: ...


@runtime_checkable
class SessionBackendActiveWork(Protocol):
    @property
    def has_tree_active_work(self) -> bool: ...


@runtime_checkable
class SessionBackendEphemeral(Protocol):
    @property
    def ephemeral(self) -> bool: ...


@runtime_checkable
class SessionBackendTurnEndActions(Protocol):
    """Optional report of what a session still does once its turn ended, such
    as archiving itself.
    """

    def keeps_open_for_turn_end_actions(self) -> bool: ...


@runtime_checkable
class SessionBackendScheduledWork(Protocol):
    """Optional report that scheduled loops are left to fire in the session."""

    @property
    def has_scheduled_loops(self) -> bool: ...

    @property
    def runs_loop_turn(self) -> bool:
        """The running turn is one a scheduled loop started here."""
        ...


@runtime_checkable
class SessionBackendLoopScheduling(Protocol):
    @property
    def has_child_scheduled_loops(self) -> bool: ...

    @property
    def unpersisted_defer_until(self) -> float | None: ...

    def next_root_loop_due_in(self) -> float: ...

    async def fire_due_scheduled_loop(self) -> bool: ...


@runtime_checkable
class SessionBackendParkedWork(Protocol):
    @property
    def has_active_goal(self) -> bool: ...

    @property
    def has_owed_reply(self) -> bool: ...


@runtime_checkable
class SessionBackendLeftTurnEnd(Protocol):
    """Optional report that the resume that opened the session ended, as
    interrupted, a turn a stopped process left instead of carrying it on.
    """

    @property
    def ended_left_turn(self) -> bool: ...


@runtime_checkable
class SessionBackendRunningTurnAnnouncement(Protocol):
    """Optional re-announcement of a running turn to a newly attached client."""

    async def announce_running_turn(self) -> None: ...


@runtime_checkable
class SessionBackendClientWidening(Protocol):
    """Optional widening of a running session with the folders a client
    attaching to it names beside its cwd.
    """

    async def widen_for_client(self, options: AgentConfig | None) -> None: ...


@runtime_checkable
class SessionBackendAnnouncements(Protocol):
    """Optional: the backend numbers a session event the Vibe Host announces
    itself (an artifact, a folder or worktree change, a worktree failure) on
    the session's own sequence, in its event stream.

    ``announce`` returns ``False`` for an event it cannot number: one of
    another session, or of a kind it does not stream.
    """

    def announce(self, method: str, params: EventNotificationParams) -> bool: ...


@runtime_checkable
class SessionBackendHeldEvents(Protocol):
    """Optional barrier on the events a backend held for its next subscriber."""

    async def wait_for_held_events(self) -> None: ...


@runtime_checkable
class SessionBackendChildSessionIndex(Protocol):
    """Optional child-session index used to reject deletion of live children."""

    def references_child(self, session_id: str) -> bool: ...


@runtime_checkable
class SessionBackendOidcMigration(Protocol):
    """Optional server-side OIDC soft-migration eligibility check on the active session."""

    def console_base_url(self) -> str: ...

    async def check_oidc_migration_eligibility(self) -> OidcMigrationEligibility: ...


@runtime_checkable
class SessionBackendOidcTenantSwitch(Protocol):
    """Optional in-session OIDC tenant switch reservation hook on the active session."""

    def tenant_switch_reservation(
        self, session_id: str
    ) -> AbstractAsyncContextManager[None]: ...


@runtime_checkable
class SessionBackendExperimentsRefresh(Protocol):
    """Optional mid-session GrowthBook re-evaluation on auth or tenant switches."""

    def refresh_experiments_for_auth_change(self) -> None: ...


class SessionBackendHost(Protocol):
    @property
    def harness_kind(self) -> SessionBackendKind: ...

    async def start(self, params: SessionStartParams) -> SessionLifecycleResult: ...

    async def resume(self, params: SessionResumeParams) -> SessionLifecycleResult: ...

    async def continue_latest(
        self, params: SessionContinueParams
    ) -> SessionLifecycleResult: ...

    async def fork(self, params: SessionForkParams) -> SessionForkResult: ...

    async def list(self, params: SessionListParams) -> SessionListResponse: ...

    async def read(self, params: SessionReadParams) -> SessionReadResponse: ...

    async def rename(
        self, params: SessionTitleUpdateParams
    ) -> SessionTitleUpdateResponse: ...

    async def shutdown(self) -> None: ...


@runtime_checkable
class SessionBackendHostMailbox(Protocol):
    """Optional durable inbox for a session no process can open."""

    async def leave_session_message(
        self, session_id: str, enqueue: dict[str, Any]
    ) -> None: ...


@runtime_checkable
class SessionBackendHostPin(Protocol):
    """Optional selected-backend ownership of durable session pinning."""

    async def pin(self, params: SessionPinParams) -> SessionPinResponse: ...


@runtime_checkable
class SessionBackendHostStorageRoot(Protocol):
    async def storage_root(self, options: AgentConfig | None = None) -> Path:
        """The store sessions are saved in, as a session read finds it; with
        ``options``, the one a resume with them opens from (a project's config
        may name its own).
        """
        ...


@runtime_checkable
class SessionBackendHostListingCache(Protocol):
    def invalidate_listings(self) -> None: ...


@runtime_checkable
class SessionBackendHostLeaseWatch(Protocol):
    def watch_leases(self) -> AsyncGenerator[dict[str, SessionLeaseHolder | None]]: ...


@runtime_checkable
class SessionBackendHostSeenState(Protocol):
    """Optional selected-backend ownership of durable session seen state."""

    async def mark_as_seen(self, params: SessionMarkAsSeenParams) -> EmptyResponse: ...

    async def mark_as_unseen(
        self, params: SessionMarkAsUnseenParams
    ) -> EmptyResponse: ...


@runtime_checkable
class SessionBackendHostConfigRead(Protocol):
    """Optional selected-backend ownership of a stored session's configuration."""

    async def read_config(self, params: ConfigReadParams) -> ConfigReadResponse: ...


@runtime_checkable
class SessionBackendHostHistoryList(Protocol):
    """Optional selected-backend paging of a stored session's history."""

    async def list_history(
        self, params: SessionHistoryListParams
    ) -> SessionHistoryListResponse: ...


@runtime_checkable
class SessionBackendHostArtifacts(Protocol):
    """Optional selected-backend ownership of a session's artifacts.

    Lets a connection with no session attached (Desktop's catalogue channel)
    answer ``artifacts/`` from the session's persisted state, the way stored
    session reads do.
    """

    async def list_artifacts(
        self, params: ArtifactsListParams
    ) -> ArtifactsListResponse: ...

    async def mark_artifacts_viewed(
        self, params: ArtifactsMarkViewedParams
    ) -> EmptyResponse: ...

    async def sync_artifacts(self, params: ArtifactsSyncParams) -> EmptyResponse: ...

    async def run_artifact_action(
        self, params: ArtifactsRunActionParams
    ) -> ArtifactsRunActionResponse: ...

    def subscribe_artifacts(
        self, notify: Callable[[str, EventNotificationParams], None]
    ) -> Callable[[], None]: ...


@runtime_checkable
class SessionBackendHostSubscriptions(Protocol):
    """Optional selected-backend ownership of a session's subscriptions, which
    a stored session answers from its persisted state like ``artifacts/``.
    """

    async def list_subscriptions(
        self, params: SubscriptionsListParams
    ) -> SubscriptionsListResponse: ...

    async def set_subscription(
        self, params: SubscriptionsSetParams
    ) -> SubscriptionsSetResponse: ...


@runtime_checkable
class SessionBackendHostArchive(Protocol):
    """Optional selected-backend ownership of durable session archiving."""

    async def archive(self, params: SessionArchiveParams) -> SessionArchiveResponse: ...


@runtime_checkable
class SessionBackendHostDelete(Protocol):
    """Optional selected-backend ownership of durable session deletion."""

    async def delete(self, params: SessionDeleteParams) -> EmptyResponse: ...


@runtime_checkable
class SessionBackendHostRelocate(Protocol):
    """Optional selected-backend ownership of attached or stored relocation."""

    async def relocate(
        self, params: SessionRelocateParams, attached: SessionBackend | None
    ) -> SessionRelocateResponse: ...


@runtime_checkable
class SessionBackendHostMove(Protocol):
    """Optional selected-backend ownership of moving a session to another project."""

    async def move(
        self, params: SessionMoveParams, attached: SessionBackend | None
    ) -> SessionMoveResponse: ...


@runtime_checkable
class SessionBackendHistoryClearHost(Protocol):
    async def clear_history(
        self, source: SessionBackend, params: SessionHistoryClearParams
    ) -> SessionHistoryClearResult: ...


@runtime_checkable
class SessionBackendRewindForkHost(Protocol):
    """Optional Host ownership of the fork half of ``session/rewind``.

    A backend whose sessions are immutable stores cannot rewind into a new
    session from inside the session it is rewinding: the replacement has to be
    opened by whoever owns session identity. Backends that rewind in place
    answer ``session/rewind`` themselves and do not implement this.
    """

    async def rewind_fork(
        self, source: SessionBackend, params: SessionRewindParams
    ) -> SessionRewindForkResult: ...


@runtime_checkable
class SessionBackendHostClientLoss(Protocol):
    """Optional report that the client went away without a ``session/stop``."""

    def mark_client_disconnected(self) -> None: ...

    def mark_client_reconnected(self) -> None: ...


@runtime_checkable
class SessionBackendHostGatedContinue(Protocol):
    """Optional ``session/continue`` that opens the session it picks under
    ``opening(session_id)``, as a resume opens its own: on the shared app
    server, a session another connection holds is refused there, before it is
    opened.
    """

    async def continue_latest_opening(
        self,
        params: SessionContinueParams,
        opening: Callable[[str], AbstractAsyncContextManager[None]],
    ) -> SessionLifecycleResult: ...


@runtime_checkable
class SessionBackendHostSavedOpenOptions(Protocol):
    """Optional resume with the options the session's owner last opened it
    with, for a resume the app server makes alone.
    """

    async def resume_with_saved_open_options(
        self, params: SessionResumeParams
    ) -> SessionLifecycleResult: ...


@runtime_checkable
class SessionBackendHostBackgroundTasks(Protocol):
    """Optional background-task owner attached to a backend host."""

    async def stop_background_tasks(self, current: Any) -> list[BaseException]: ...
