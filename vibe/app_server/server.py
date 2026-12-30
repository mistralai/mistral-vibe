from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
import concurrent.futures
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
    suppress,
)
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum, auto
import functools
import os
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any, Literal, cast
import weakref

from pydantic import JsonValue, TypeAdapter, ValidationError

from mistralai_vibe_local_harness.vibe import store_read_caller
from vibe import __version__
from vibe.app_server._account import AccountGateway
from vibe.app_server._client_hooks import (
    ClientHookExecutionError,
    ClientHookMalformedResponseError,
    ClientHookRunner,
    validate_client_hook_definitions,
)
from vibe.app_server._client_provided_tools import (
    ClientToolCall,
    ClientToolCaller,
    ClientToolError,
    ClientToolPermissionContext,
    ClientToolResult,
    ClientToolRunner,
)
from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._connection_protocol import (
    AgentPlugin,
    ClientHookDefinitionParams,
    ClientHookInvokeParams,
    ClientHookInvokeResponse,
    ClientToolCallerParams,
    ClientToolCallParams,
    ClientToolCallResponse,
    ClientToolDefinitionParams,
    ClientToolResolvePermissionParams,
    ClientToolResolvePermissionResponse,
)
from vibe.app_server._credential_selection import (
    MISTRAL_API_KEY_ENV,
    AuthMechanism,
    AuthTelemetrySnapshot,
    ConnectionCredentialSelection,
    ResolvedAuthMechanism,
    _uses_extension_oidc,
    await_cli_mechanism_reads,
    select_platform_credentials,
)
from vibe.app_server._delivery_receipts import (
    runtime_generation_mismatch_data,
    runtime_generation_mismatch_message,
)
from vibe.app_server._dispatch import (
    UNREADABLE_DATA_MESSAGE,
    DispatchResult,
    RequestFailure,
    UnreadableDataError,
    method_not_found,
    validate_params,
)
from vibe.app_server._event_replay_buffer import EventReplayBuffer
from vibe.app_server._execution import (
    TaskCancelTimeoutError,
    cancel_tasks,
    raise_if_cancelled,
)
from vibe.app_server._harness_errors import harness_code
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._identity import IdentityGateway
from vibe.app_server._idle_release import (
    IdleSessionRelease,
    ReleaseReason,
    has_backend_work,
    is_unused,
)
from vibe.app_server._imports import ImportsService
from vibe.app_server._launch_context import desktop_mcp_client_info
from vibe.app_server._left_turns import (
    AccountLender,
    LeftTurnAction,
    LeftTurns,
    LenderOf,
    ListOnOwnChannel,
    LoopReopenReport,
    LoopReopenReporting,
    LoopsOf,
    OpenLeftTurnChannel,
    Owner,
    RequestOnOwnChannel,
    ResumeOne,
    SignsInItself,
    owner_key,
)
from vibe.app_server._left_turns_claim import LeftTurnsClaim
from vibe.app_server._local_mcp_tools import LOCAL_MCP_METHODS
from vibe.app_server._local_projects import LocalProjectStore
from vibe.app_server._local_projects_controller import LOCAL_PROJECT_METHODS
from vibe.app_server._model import ProtocolModel, validate_wire
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._parked_sessions import (
    attach_parked,
    close_parked_for_delete,
    interrupt_running_turn,
    park_running_session,
)
from vibe.app_server._pending_callbacks import (
    answer_pending_callback,
    merged_answer,
    oldest_first,
    read_pending_callbacks,
)
from vibe.app_server._platform_credential_lenders import (
    AccountPlatformCredentialProvider,
    LenderAvailability,
    PlatformCredentialLenders,
    account_key,
)
from vibe.app_server._platform_credentials import (
    ConnectionPlatformCredentialProvider,
    aliases_from_declaration,
)
from vibe.app_server._project_links import PROJECT_LINK_METHODS
from vibe.app_server._resident_sessions import ResidentSessions
from vibe.app_server._runtime_host_port import stored_session_id
from vibe.app_server._scheduled_loop_registry import (
    LoopHandoffProbe,
    LoopSchedulerClaim,
    LoopWakeResult,
    OpenLoopChannel,
    ScheduledLoopRegistry,
)
from vibe.app_server._scratch_folders import scratch_folder_for
from vibe.app_server._served_session_peers import (
    PeerAnswerLost,
    PeerHeldElsewhere,
    ServedSessionPeers,
)
from vibe.app_server._session_backend_port import (
    SessionBackend,
    SessionBackendAnnouncements,
    SessionBackendCallbackSink,
    SessionBackendChildSessionIndex,
    SessionBackendClientWidening,
    SessionBackendCompactionWork,
    SessionBackendError,
    SessionBackendEvent,
    SessionBackendEventDrain,
    SessionBackendExperimentsRefresh,
    SessionBackendExtension,
    SessionBackendHeldEvents,
    SessionBackendHistoryClearHost,
    SessionBackendHost,
    SessionBackendHostArchive,
    SessionBackendHostArtifacts,
    SessionBackendHostBackgroundTasks,
    SessionBackendHostClientLoss,
    SessionBackendHostConfigRead,
    SessionBackendHostDelete,
    SessionBackendHostGatedContinue,
    SessionBackendHostHistoryList,
    SessionBackendHostLeaseWatch,
    SessionBackendHostListingCache,
    SessionBackendHostMailbox,
    SessionBackendHostMove,
    SessionBackendHostPin,
    SessionBackendHostRelocate,
    SessionBackendHostSavedOpenOptions,
    SessionBackendHostSeenState,
    SessionBackendHostStorageRoot,
    SessionBackendHostSubscriptions,
    SessionBackendLeftTurnEnd,
    SessionBackendLoopScheduling,
    SessionBackendNotificationSink,
    SessionBackendOidcMigration,
    SessionBackendOidcTenantSwitch,
    SessionBackendOpenCallbacks,
    SessionBackendOwnIds,
    SessionBackendQueuedTurnEditing,
    SessionBackendQueuedTurnSteering,
    SessionBackendResult,
    SessionBackendRewindForkHost,
    SessionBackendRunningTurnAnnouncement,
    SessionBackendRuntimeGeneration,
    SessionBackendRuntimeView,
    SessionBackendScheduledWork,
    SessionBackendTurnWork,
    SessionBackendWorktreeTrust,
    SessionEventSubscription,
)
from vibe.app_server._session_backend_services import SessionBackendServices
from vibe.app_server._session_hosts import HostedSendParams, SessionHosts
from vibe.app_server._session_lease_subscription import SessionLeaseSubscription
from vibe.app_server._session_link import SessionLink
from vibe.app_server._session_message import waiting_text
from vibe.app_server._session_ownership import (
    HolderLabel,
    describe_client,
    is_ownership_refusal,
    is_write,
    named_session,
    no_holder,
    takes_back,
)
from vibe.app_server._session_peer_routing import (
    ChannelPeerRouting,
    answer_held_session,
    held_lease_holder,
    publish_stored_change,
)
from vibe.app_server._session_peers import SessionPeerError
from vibe.app_server._session_spawn import SessionSpawnError
from vibe.app_server._session_states import (
    FollowedBackend,
    SessionStatesWatch,
    followed_state,
)
from vibe.app_server._settled_callbacks import SettledCallbacksStore
from vibe.app_server._setup import SetupAuthContext
from vibe.app_server._setup_browser_sign_in import SetupBrowserSignInHandler
from vibe.app_server._setup_oidc import (
    OidcSelectTenantParams,
    OidcSelectTenantResponse,
    OidcSignOutIncompleteFailure,
    SetupOidcHandler,
)
from vibe.app_server._setup_oidc_migration import validate_select_tenant_params
from vibe.app_server._storage_usage import (
    DuplicateCleanOperationError,
    StorageUsageService,
    touch_stale_marker,
)
from vibe.app_server._termination import InputEndingTransport
from vibe.app_server._turns_in_flight import (
    ProcessView,
    held_roots,
    interrupt_process,
    merged_read,
    merged_stop,
    process_view,
    read_process,
)
from vibe.app_server._turns_in_flight_peers import TurnsInFlightPeers
from vibe.app_server._unified_scheduled_loops import (
    load_stored_loops,
    stored_loops_path,
)
from vibe.app_server._vibe_bot import (
    VIBE_BOT_ANSWER_LOCAL_METHOD,
    VIBE_BOT_ARCHIVE_LOCAL_METHOD,
    VIBE_BOT_CLIENT_ID_FILE,
    VIBE_BOT_METHODS,
    VIBE_BOT_REPORT_METHOD,
    VIBE_BOT_SEND_LOCAL_METHOD,
    VIBE_BOT_START_LOCAL_METHOD,
    VIBE_BOT_STOP_LOCAL_METHOD,
    VibeBotAnswerLocalParams,
    VibeBotArchiveLocalParams,
    VibeBotCallRefused,
    VibeBotController,
    VibeBotEmpty,
    VibeBotLocalSessionGone,
    VibeBotLocalSessions,
    VibeBotNotServed,
    VibeBotReportParams,
    VibeBotReportResponse,
    VibeBotSendLocalParams,
    VibeBotSendLocalResponse,
    VibeBotStartLocalParams,
    VibeBotStartLocalResponse,
    VibeBotStopLocalParams,
    bot_sender_id,
)
from vibe.app_server._vibe_bot_tools import (
    VIBE_BOT_MCP_CACHE_DIR,
    HarnessLocalMCP,
    LocalMCP,
    LocalTools,
)
from vibe.app_server._vibe_home_access import vibe_home_access_denied
from vibe.app_server._worktree_deletion import (
    DeletedSessionsWorktrees,
    remove_deleted_sessions_worktrees,
)
from vibe.app_server.connector_catalog import (
    ConnectorCatalogService,
    SessionConnectorCatalogBinding,
)
from vibe.app_server.events import (
    CallbackRequested,
    ConnectorAuthorizationRequiredEvent,
    MCPAuthorizationRequiredEvent,
)
from vibe.app_server.models import OpenCallbackState, PublicCallbackEntry, PublicSession
from vibe.app_server.protocol import (
    APP_SERVER_PROTOCOL_VERSION,
    PEER_REFUSAL_BUSY,
    SERVER_METHODS,
    SESSION_SPAWN_METHOD,
    SESSION_STATES_CHANGED_METHOD,
    AgentSwitchParams,
    ApprovalPolicySwitchParams,
    ArtifactCreatedParams,
    ArtifactDismissedParams,
    ArtifactsListParams,
    ArtifactsMarkViewedParams,
    ArtifactsRunActionParams,
    ArtifactsSyncParams,
    ArtifactUpdatedParams,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResultError,
    CallbackResultParams,
    ClientAccount,
    ClientCapabilities,
    ClientInfo,
    ConfigChangedParams,
    ConfigReadParams,
    ConfigReloadParams,
    ConfigSubscribeParams,
    ConfigWriteParams,
    ContextInjectParams,
    CutSessionsReadParams,
    CutSessionsReadResponse,
    EmptyResponse,
    EventNotificationParams,
    EventsReadParams,
    ImportDiscoveryParams,
    ImportJobReadParams,
    ImportJobStartParams,
    ImportJobUpdatedParams,
    InitializeParams,
    InitializeResponse,
    JsonRpcEnvelope,
    JsonRpcErrorResponse,
    JsonRpcProtocolError,
    JsonRpcSuccessResponse,
    LeftTurnEntry,
    LeftTurnsInterruptParams,
    LeftTurnsInterruptResponse,
    LeftTurnsReadParams,
    LeftTurnsReadResponse,
    LeftTurnsStatus,
    LocalProjectCloudOwner,
    MCPAuthUrlParams,
    ModelConfigWriteParams,
    Notification,
    PageRequest,
    PeerDelivery,
    PendingCallbackAnswerParams,
    PendingCallbackAnswerResponse,
    PendingCallbacksReadParams,
    PendingCallbacksReadResponse,
    PlatformCredentialsInvalidatedParams,
    PlatformCredentialsResolveParams,
    PlatformCredentialsResolveResponse,
    ProtocolError,
    ProtocolErrorCode,
    PublicSessionArtifact,
    ServerInfo,
    ServerRequest,
    SessionArchiveParams,
    SessionArchiveResponse,
    SessionBotApprovalParams,
    SessionClientLossUpdateParams,
    SessionCompactParams,
    SessionContinueParams,
    SessionContinueResponse,
    SessionDeleteParams,
    SessionForkParams,
    SessionHandoffParams,
    SessionHistoryClearParams,
    SessionHistoryClearResponse,
    SessionHistoryListParams,
    SessionListParams,
    SessionMarkAsSeenParams,
    SessionMarkAsUnseenParams,
    SessionMoveParams,
    SessionMoveResponse,
    SessionPeerArchiveParams,
    SessionPeerArchiveResponse,
    SessionPeerListParams,
    SessionPeerListResponse,
    SessionPeerMarkSeenParams,
    SessionPeerMarkSeenResponse,
    SessionPeerPinParams,
    SessionPeerPinResponse,
    SessionPeerReadParams,
    SessionPeerReadResponse,
    SessionPeerRenameParams,
    SessionPeerRenameResponse,
    SessionPeerRestoreParams,
    SessionPeerRestoreResponse,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
    SessionPinParams,
    SessionPinResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionReleasedParams,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionRewindParams,
    SessionSettingsUpdateParams,
    SessionSnapshotParams,
    SessionSpawnParams,
    SessionSpawnResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionStatesChangedParams,
    SessionStatesSubscribeParams,
    SessionTitleUpdateParams,
    SessionTitleUpdateResponse,
    SessionUpdatedParams,
    SessionViewParams,
    SetupStoreCredentialResponse,
    StoppedLeftTurnEntry,
    StoppedTurnInFlightEntry,
    StorageLeftoversCleanCancelParams,
    StorageLeftoversCleanParams,
    StorageLeftoversCleanProgressParams,
    StorageSessionKept,
    StorageSessionKeptReason,
    StorageSessionsDeleteParams,
    StorageSessionsDeleteResponse,
    StorageUsageReadParams,
    StorageUsageRefreshParams,
    StorageUsageUpdatedParams,
    StoredSessionSubscribeParams,
    StoredSessionUpdatedParams,
    SubscriptionsListParams,
    SubscriptionsSetParams,
    TransportKind,
    TurnEnqueueParams,
    TurnInterruptParams,
    TurnQueueEditAbandonParams,
    TurnQueueEditCancelParams,
    TurnQueueEditSaveParams,
    TurnQueueEditStartParams,
    TurnQueueReadParams,
    TurnQueueRemoveParams,
    TurnQueueReplaceParams,
    TurnQueueResumeParams,
    TurnQueueSteerParams,
    TurnRetryParams,
    TurnsInFlightInterruptParams,
    TurnsInFlightInterruptResponse,
    TurnsInFlightReadParams,
    TurnsInFlightReadResponse,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
    UnansweredProcess,
    format_invalid_params_issues,
    validate_callback_acknowledgement,
    validate_json_rpc_envelope,
)
from vibe.app_server.transport import (
    ClientLossAwareTransport,
    JsonRpcTransport,
    ResyncingTransport,
)
from vibe.core.hooks.models import _DEFAULT_HOOK_TIMEOUT
from vibe.core.paths import VIBE_HOME, WORKTREES_DIR
from vibe.core.platform_auth import PlatformCredentialProvider
from vibe.core.telemetry.send import TelemetryClient
from vibe.core.utils.shell import uses_posix_shell
from vibe.observability.logging import logger
from vibe.observability.sentry import (
    capture_sentry_exception,
    cli_crash_reporting_available,
    init_cli_sentry,
    report_unhandled_asyncio_errors,
)
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils.api_keys import connection_api_key_policy
from vibe.utils.http import mcp_user_agent
from vibe.utils.keyring_reads import after_keyring_reads
from vibe.utils.session_environment import SessionEnvironment, using_session_environment
from vibe.utils.session_id import shorten_session_id

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import MCPClientInfo
    from vibe.app_server._local_mcp_tools import LocalMCPTools
    from vibe.app_server._process_services import StartupTiming
    from vibe.app_server._session_backend_port import ResolvedMCPCatalog
    from vibe.app_server.mcp_catalog import MCPCatalogService
    from vibe.app_server.plugin_catalog import PluginCatalogService
    from vibe.core.config import VibeConfigSchema
    from vibe.setup.auth._oidc_migration import OidcMigrationEligibility


# How long a close waits for session deletes whose client left: a delete first
# waits for the session's SessionEnd hooks, bounded by their timeout.
_DELETE_DRAIN_SECONDS = _DEFAULT_HOOK_TIMEOUT + 30
# How long it then waits for the deletes it cancelled.
_DELETE_CANCEL_SECONDS = 10
_NO_SESSION_MESSAGE = "Start, resume, or continue a session before using this method"
_STUCK_STARTING_SECONDS = 300.0
# Above the retry backoff cap (SEND_RETRY_MAX_SECONDS), or a retried bot never warns.
_STARTING_GAP_SECONDS = 150.0
# How long ``initialize`` waits for the client's folder to resolve before it
# fails, so that the CLI falls back to a server of its own. Well below the 30 s
# the CLI gives the whole connect (vibe-rs ``SPAWN_DEADLINE``).
_CLIENT_FOLDER_TIMEOUT_SECONDS = 10.0
# How many client folders may resolve at once in this process, each on a
# thread of its own. A healthy resolve takes well under a millisecond, so a
# full count means hung folders: a new client then fails at once (the CLI falls
# back) instead of leaving one more thread stuck.
_CLIENT_FOLDER_RESOLVERS = threading.BoundedSemaphore(8)


async def _client_environment(
    variables: Mapping[str, str], cwd: str | None
) -> SessionEnvironment:
    """The client's environment, built off the loop: resolving its folder
    reads the file system, which a slow or network-mounted folder would stall
    for every client of a shared server.

    Built on a daemon thread of its own, not the default executor: a folder
    that never answers then holds one idle thread, never a pool worker the
    server's other reads need, and never blocks exit.

    Raises :class:`RequestFailure` when the folder does not resolve within
    ``_CLIENT_FOLDER_TIMEOUT_SECONDS``, or at once when
    ``_CLIENT_FOLDER_RESOLVERS`` threads are still resolving.
    """
    # The one taken: the thread gives it back when it ends, not when the wait
    # gives up.
    resolvers = _CLIENT_FOLDER_RESOLVERS
    if not resolvers.acquire(blocking=False):
        raise RequestFailure(
            ProtocolErrorCode.INTERNAL_ERROR,
            "Too many client folders are still resolving",
        )
    built: concurrent.futures.Future[SessionEnvironment] = concurrent.futures.Future()

    def build() -> None:
        try:
            # Running, it can no longer be cancelled: a late answer is dropped
            # by ``wrap_future``, never set on a cancelled future.
            if not built.set_running_or_notify_cancel():
                return
            try:
                built.set_result(SessionEnvironment.from_client(variables, cwd))
            except BaseException as exc:
                built.set_exception(exc)
        finally:
            resolvers.release()

    try:
        threading.Thread(target=build, name="vibe-client-folder", daemon=True).start()
    except BaseException:
        resolvers.release()
        raise
    try:
        # ``wrap_future`` drops a late answer itself: once the wait gave up, or
        # once the loop closed.
        return await asyncio.wait_for(
            asyncio.wrap_future(built), timeout=_CLIENT_FOLDER_TIMEOUT_SECONDS
        )
    except TimeoutError:
        raise RequestFailure(
            ProtocolErrorCode.INTERNAL_ERROR,
            "The client's folder did not resolve within"
            f" {_CLIENT_FOLDER_TIMEOUT_SECONDS:g} s",
        ) from None


class InitializationState(StrEnum):
    UNINITIALIZED = auto()
    INITIALIZE_RECEIVED = auto()
    INITIALIZED = auto()


type SessionBackendHostFactory = Callable[[SessionBackendServices], SessionBackendHost]


# Requests that can hand the connection a different session. Their answer is
# what tells the client the session changed, so notifications raised while they
# run are held back and flushed once it has been sent: an event naming the new
# session ahead of the response reaches a client still projecting the old one.
_SESSION_ATTACHMENT_CANDIDATES = frozenset({
    "session/fork",
    "session/start",
    "session/resume",
    "session/continue",
    "session/rewind",
    "session/history/clear",
})

# Requests that reopen a session another connection or process may have left
# mid-turn. The client never saw that turn's `turn/started`, so it is announced
# again, before that turn's live events are forwarded. A new session's first
# turn announces itself, and announcing it twice would reset what the client
# tracks for it.
_RUNNING_TURN_ANNOUNCEMENT_METHODS = frozenset({"session/resume", "session/continue"})

# How long open callbacks wait for that announcement to reach the client before
# they are sent anyway: a stuck event stream must not hide a question.
_RUNNING_TURN_ANNOUNCEMENT_TIMEOUT_SECONDS = 5.0

_SESSION_BACKEND_HOST_LIFECYCLE_METHODS = frozenset({
    "session/start",
    "session/resume",
    "session/continue",
})

# Requests that start or feed a turn of the session they name, or compact it:
# while one is in flight, the channel's session counts as busy for a take-back.
_TURN_WORK_METHODS = frozenset({
    # An active goal or a loop made due starts a turn on the next idle tick.
    "goal/set",
    "loops/run",
    "session/compact",
    "session/turn/enqueue",
    # Both release the edit hold and can start the next queued turn.
    "session/turn/queue/edit/cancel",
    "session/turn/queue/edit/save",
    "session/turn/queue/resume",
    "session/turn/queue/steer",
    "turn/retry",
    "turn/start",
    "turn/steer",
})

_SESSION_OPTIONAL_METHODS = frozenset({
    "agents/list",
    "config/read",
    "skills/list",
    "workspace/trust/decision",
})

_SESSION_BACKEND_METHODS = frozenset({
    "callback/result",
    "config/reload",
    "config/model/write",
    "config/write",
    "session/agent/update",
    "session/approvalPolicy/update",
    "session/compact",
    "session/context/inject",
    "session/settings/update",
    "session/turn/enqueue",
    "session/turn/queue/edit/abandon",
    "session/turn/queue/edit/cancel",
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
})


@dataclass(slots=True)
class CallbackDelivery:
    session_id: str
    callback_id: str
    answered: bool = False


@dataclass(slots=True)
class CallbackDeliveries:
    """The client's callback/call requests, and the callbacks sent since its last attach began."""

    requests: dict[int, CallbackDelivery] = field(default_factory=dict)
    # The re-send after an attach awaits its read, and live delivery runs meanwhile.
    sent_since_attach: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class PendingNotification:
    method: str
    params: ProtocolModel
    child_session: bool = False
    source_root: SessionBackend | None = None
    root_session_id: str | None = None


# Binds each `_forward_backend_events` task to the producing backend and root
# session ID without altering `_forward_backend_event`'s single-argument shape.
_FORWARDING_SOURCE: ContextVar[tuple[SessionBackend, str] | None] = ContextVar(
    "_FORWARDING_SOURCE", default=None
)


@dataclass(frozen=True, slots=True)
class _ErrorDispatch:
    error: ProtocolError
    after_response: Callable[[], None] | None = None
    on_response_abandoned: Callable[[], None] | None = None


@dataclass(slots=True)
class ChannelRuntime:
    """What a channel runs its session on. It moves, as one, with a session
    another channel attaches to: the session reaches its client only through
    ``link``.
    """

    link: SessionLink
    _session_backend_host: SessionBackendHost | None
    _session_backend_host_factory: Callable[[], SessionBackendHost] | None
    host_handler: HostRequestHandler
    mcp_catalog_service: MCPCatalogService | None
    connector_catalog_service: ConnectorCatalogService | None
    plugin_catalog_service: PluginCatalogService | None
    imports_service: ImportsService | None
    configure_agent_plugins: (
        Callable[
            [list[AgentPlugin], list[ClientToolDefinitionParams], ClientToolRunner],
            None,
        ]
        | None
    )
    configure_client_hooks: (
        Callable[[list[ClientHookDefinitionParams], ClientHookRunner], None] | None
    )
    # The hosts of the sessions this process does not run.
    session_hosts: SessionHosts

    @property
    def session_backend_host(self) -> SessionBackendHost:
        if self._session_backend_host is None:
            factory = self._session_backend_host_factory
            if factory is None:
                raise TypeError(
                    "session_backend_host_factory must return a SessionBackendHost"
                )
            host = factory()
            if host is None:
                raise TypeError(
                    "session_backend_host_factory must return a SessionBackendHost"
                )
            self._session_backend_host = host
            self._session_backend_host_factory = None
        return self._session_backend_host

    def session_backend_host_if_ready(self) -> SessionBackendHost | None:
        return self._session_backend_host


# `session/list` takes at most this many ids a page.
_STORED_TITLES_PAGE = 500


class AppServer:  # noqa: PLR0904 - serves every session request a client and its sessions make
    _root: SessionBackend | None = None
    _config_changes: ConfigChanges | None = None
    _open_sessions: OpenSessions | None = None
    _refresh_open_experiments: Callable[[], None] | None = None
    # Reset with ``_client_info``: the account the client reported at initialize.
    _client_account: ClientAccount | None = None
    # This connection's lending provider; kept after a close, so a parked
    # session can still ask about its account's lenders.
    _lending: AccountPlatformCredentialProvider | None = None
    _client_instance: str | None = None
    # The environment the client sent at initialize, for every session it
    # opens; kept after a close, as ``_lending`` is, for a session it left
    # running. ``None``: the process's own.
    _environment: SessionEnvironment | None = None

    def __init__(  # noqa: PLR0913, PLR0915 - one collaborator per concern, all keyword-only
        self,
        transport: JsonRpcTransport,
        *,
        session_backend_host_factory: SessionBackendHostFactory,
        host_handler: HostRequestHandler,
        oidc_tenants: OidcTenantResolver,
        platform_credential_lenders: PlatformCredentialLenders,
        transport_kind: TransportKind = "in_process",
        account_gateway: AccountGateway | None = None,
        identity_gateway: IdentityGateway | None = None,
        mcp_catalog_service: MCPCatalogService | None = None,
        connector_catalog_service: ConnectorCatalogService | None = None,
        plugin_catalog_service: PluginCatalogService | None = None,
        imports_service: ImportsService | None = None,
        storage_usage: StorageUsageService | None = None,
        startup_timing: StartupTiming | None = None,
        config_changes: ConfigChanges | None = None,
        vibe_bot_sessions: VibeBotLocalSessions | None = None,
        local_mcp_tools: Callable[[Callable[[], ClientInfo]], LocalMCPTools]
        | None = None,
        session_hosts: SessionHosts,
        configure_agent_plugins: Callable[
            [list[AgentPlugin], list[ClientToolDefinitionParams], ClientToolRunner],
            None,
        ]
        | None = None,
        configure_client_hooks: Callable[
            [list[ClientHookDefinitionParams], ClientHookRunner], None
        ]
        | None = None,
        open_sessions: OpenSessions | None = None,
        resident_sessions: ResidentSessions | None = None,
        left_turns: LeftTurns | None = None,
        scheduled_loops: ScheduledLoopRegistry | None = None,
        open_left_turn_channel: OpenLeftTurnChannel | None = None,
        open_loop_channel: OpenLoopChannel | None = None,
        list_on_own_channel: ListOnOwnChannel | None = None,
        request_on_own_channel: RequestOnOwnChannel | None = None,
        left_turn_session: str | None = None,
        turns_in_flight_peers: TurnsInFlightPeers | None = None,
        session_states: SessionStatesWatch | None = None,
        settled_callbacks: SettledCallbacksStore | None = None,
        on_initialized: Callable[[], None] | None = None,
        invalidate_account: Callable[[str | None], None] | None = None,
        refresh_experiments: Callable[[], None] | None = None,
        park_on_close: bool = True,
        client_pid: int | None = None,
        lazy_session_backend_host: bool = False,
    ) -> None:
        self._root: SessionBackend | None = None
        self._root_owner: Owner | None = None
        # With ``open_sessions``: a session still running when the channel
        # closes keeps running, parked, rather than stop. On the shared server
        # it is the connection's keep-running switch, off until its client
        # sets it with ``session/clientLoss/update``.
        self._park_on_close = park_on_close
        # A ``session/stop`` began on the channel: the switch stays off.
        self._stop_begun = False
        # The client process at the other end, when the transport tells it:
        # the shared server names it to a connection it refuses a write.
        self._client_pid = client_pid
        self._holder_label: HolderLabel | None = None
        self._session_states = session_states
        self._owns_settled_callbacks = settled_callbacks is None
        self._settled_callbacks = settled_callbacks or SettledCallbacksStore()
        self._on_initialized = on_initialized
        self._invalidate_account = invalidate_account
        self._refresh_open_experiments = refresh_experiments
        # The connection's ``sessionStates`` changes, until it ends.
        self._stop_session_states: Callable[[], None] | None = None
        self._setup_oidc, self._setup_browser_sign_in = (
            SetupOidcHandler(
                lambda client: self._host_handler.setup_telemetry(client),
                on_auth_mechanism_selected=self._select_connection_auth_mechanism,
                on_credentials_changed=self._on_cli_oidc_credentials_changed,
                on_api_key_migrated=self._on_api_key_migrated,
                check_migration_eligibility=self._check_oidc_migration_eligibility,
                fetch_oidc_customer_id=self._fetch_oidc_customer_id,
                check_login_supported=self._check_cli_login_supported,
            ),
            SetupBrowserSignInHandler(),
        )
        self._transport: JsonRpcTransport | None = transport
        self._initialization = InitializationState.UNINITIALIZED
        self._client_info: ClientInfo | None = None
        self._client_capabilities = ClientCapabilities()
        self._next_request_id = 1
        self._event_watermarks: dict[str, int] = {}
        self._event_replay = EventReplayBuffer()
        self._replay_attached_root_id: str | None = None
        self._callback_deliveries = CallbackDeliveries()
        self._platform_credential_requests: dict[
            int, asyncio.Future[PlatformCredentialsResolveResponse]
        ] = {}
        self._abandoned_platform_credential_requests: set[int] = set()
        self._client_requests: dict[int, _ClientRequest] = {}
        # Given up on our side; the client may still answer.
        self._unanswered_client_requests: dict[int, str] = {}
        self._closing_client_hooks = False
        self._request_tasks: set[asyncio.Task[None]] = set()
        self._last_request_id: int | str | None = None
        self._idle_release = IdleSessionRelease(
            idle=self._idle_for_release,
            release=self._release_idle_session,
            received=lambda: self._last_request_id,
            residents=resident_sessions,
            resident_cap=self._read_resident_cap,
        )
        self._crash_reporting_task: asyncio.Task[None] | None = None
        self._crash_reporting_tasks: set[asyncio.Task[None]] = set()
        self._leases = SessionLeaseSubscription(self._send_notification)
        # The connection's artifacts/subscribe, until it ends.
        self._unsubscribe_artifacts: Callable[[], None] | None = None
        # The connection's config/subscribe, until it ends.
        self._config_changes = config_changes
        self._unsubscribe_config: Callable[[], None] | None = None
        self._unsubscribe_stored: Callable[[], None] | None = None
        self._backend_event_task: asyncio.Task[None] | None = None
        self._backend_event_backend: SessionBackend | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._connection_attached = False
        self._attaching = False
        self._pending_notifications: list[PendingNotification] = []
        self._request_error: BaseException | None = None
        self._close_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_lock_owner: asyncio.Task[Any] | None = None
        self._connection_lock = asyncio.Lock()
        self._attachment_lock = asyncio.Lock()
        # Requests replacing the attached session, until their replacement is
        # adopted. Manual compaction is refused meanwhile.
        self._root_replacements = 0
        self._closed = False
        self._closing_root = False
        self._held_requests = 0
        # Requests that start or feed a turn (``_TURN_WORK_METHODS``), from
        # their receipt until answered.
        self.turn_requests_in_flight = 0
        self._held_requests_drained = asyncio.Event()
        self._held_requests_drained.set()
        self._shutdown_complete = False
        self._account_gateway = account_gateway
        self._identity_gateway = identity_gateway
        self._platform_credentials: ConnectionPlatformCredentialProvider | None = None
        # This connection's providers, built at ``initialize`` once the client
        # is known, and kept for the connection's lifetime.
        self._credential_selection: ConnectionCredentialSelection | None = None
        self._storage_usage = storage_usage
        self._startup_timing = startup_timing
        link = SessionLink(self)
        if lazy_session_backend_host:
            eager_host: SessionBackendHost | None = None
            deferred_factory: Callable[[], SessionBackendHost] | None = lambda: (
                session_backend_host_factory(link)
            )
        else:
            eager_host = session_backend_host_factory(link)
            if eager_host is None:
                raise TypeError(
                    "session_backend_host_factory must return a SessionBackendHost"
                )
            deferred_factory = None
        self._runtime = ChannelRuntime(
            link=link,
            _session_backend_host=eager_host,
            _session_backend_host_factory=deferred_factory,
            host_handler=host_handler,
            mcp_catalog_service=mcp_catalog_service,
            connector_catalog_service=connector_catalog_service,
            plugin_catalog_service=plugin_catalog_service,
            imports_service=imports_service,
            configure_agent_plugins=configure_agent_plugins,
            configure_client_hooks=configure_client_hooks,
            session_hosts=session_hosts,
        )
        self._vibe_bot = self._new_vibe_bot(vibe_bot_sessions)
        # The user's local MCP tools, served without a session.
        self._local_mcp_tools = (
            None
            if local_mcp_tools is None
            else local_mcp_tools(self._initialized_client_info)
        )
        # This connection's storage/usage/updated, from its first storage call.
        self._stop_storage_updates: Callable[[], None] | None = None
        self._oidc_tenants = oidc_tenants
        self._pre_clear_oidc_tenants: list[OidcTenantResolver] = []
        self._platform_credential_lenders = platform_credential_lenders
        self._open_sessions = open_sessions
        self._cuts = open_sessions.cuts if open_sessions is not None else None
        # With ``left_turn_session``, this channel is the process's own resume
        # of that session: it waits for no one, and borrows a sign-in without
        # lending its own.
        (
            self._left_turns,
            self._scheduled_loops,
            self._open_left_turn_channel,
            self._open_loop_channel,
            self._left_turn_session,
            self._turns_in_flight_peers,
        ) = (
            left_turns,
            scheduled_loops,
            open_left_turn_channel,
            open_loop_channel,
            left_turn_session,
            turns_in_flight_peers,
        )
        self._list_on_own_channel = list_on_own_channel
        self._request_on_own_channel = request_on_own_channel
        self._first_listing_answered = asyncio.Event()
        self._loop_handoff = LoopHandoffProbe(
            self._scheduled_loops, self._owner_key, self._loop_storage_root
        )

    @property
    def session_link(self) -> SessionLink:
        return self._runtime.link

    @property
    def _link(self) -> SessionLink:
        return self._runtime.link

    @property
    def _session_backend_host(self) -> SessionBackendHost:
        return self._runtime.session_backend_host

    @property
    def _host_handler(self) -> HostRequestHandler:
        return self._runtime.host_handler

    @property
    def _mcp_catalog_service(self) -> MCPCatalogService | None:
        return self._runtime.mcp_catalog_service

    @property
    def _connector_catalog_service(self) -> ConnectorCatalogService | None:
        return self._runtime.connector_catalog_service

    @property
    def _plugin_catalog_service(self) -> PluginCatalogService | None:
        return self._runtime.plugin_catalog_service

    @property
    def _imports_service(self) -> ImportsService | None:
        return self._runtime.imports_service

    @property
    def _configure_agent_plugins(
        self,
    ) -> (
        Callable[
            [list[AgentPlugin], list[ClientToolDefinitionParams], ClientToolRunner],
            None,
        ]
        | None
    ):
        return self._runtime.configure_agent_plugins

    @property
    def _configure_client_hooks(
        self,
    ) -> Callable[[list[ClientHookDefinitionParams], ClientHookRunner], None] | None:
        return self._runtime.configure_client_hooks

    def _require_root(self) -> SessionBackend:
        if self._root is None:
            raise RuntimeError("No app-server session runtime is active")
        return self._root

    def _require_imports(self) -> ImportsService:
        if self._imports_service is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED, "Imports are not configured"
            )
        return self._imports_service

    def _crash_reporting_client(self) -> ClientInfo | None:
        # Only the terminal UI hands a DSN: Desktop, run servers and vibe-acp never do.
        return self._client_info if cli_crash_reporting_available() else None

    def _gate_crash_reporting(self, read_gate: Callable[[], Awaitable[bool]]) -> None:
        """Applies the crash-report gate off the request path, in the order asked."""
        client = self._crash_reporting_client()
        if client is None:
            return
        previous = self._crash_reporting_task

        async def gate() -> None:
            if previous is not None:
                await asyncio.wait({previous})
            try:
                enabled = await read_gate()
                await asyncio.to_thread(_init_crash_reporting, client, enabled=enabled)
                if enabled:
                    report_unhandled_asyncio_errors(asyncio.get_running_loop())
            except Exception:
                logger.warning("Could not configure crash reporting", exc_info=True)

        task = asyncio.create_task(gate())
        self._crash_reporting_task = task
        # Every gate, not only the last: shutdown must stop an earlier opt-in too.
        self._crash_reporting_tasks.add(task)
        task.add_done_callback(self._crash_reporting_tasks.discard)

    def _note_self_hosted_deployment(self) -> None:
        """Every client, with or without crash reporting, gets the log line."""

        async def note() -> None:
            try:
                await self._host_handler.log_self_hosted_services()
            except Exception:
                logger.warning("Could not read the deployment's config", exc_info=True)

        task = asyncio.create_task(note())
        # Cancelled with the crash-reporting gates at shutdown.
        self._crash_reporting_tasks.add(task)
        task.add_done_callback(self._crash_reporting_tasks.discard)

    def _configure_crash_reporting(self, backend: SessionBackend) -> None:
        """The attached session's config gates reporting, as the TUI's at Ready."""
        if not isinstance(backend, SessionBackendRuntimeView):
            return
        try:
            enabled = (
                backend.runtime_updated_params().runtime.config.crash_reports_enabled
            )
        except Exception:
            logger.warning("Could not read the crash-report gate", exc_info=True)
            return
        self._gate_crash_reporting(lambda: _resolved(enabled))

    def _report_dispatch_error(
        self, method: str, exc: Exception, *, boundary: str = "app_server_dispatch"
    ) -> None:
        # vibe-acp reports its own failures, including the ones it gets from here.
        if self._crash_reporting_client() is None:
            return
        tags = {"vibe_boundary": boundary, "app_server_method": method}
        fingerprint = None
        if isinstance(exc, SessionBackendError) and (code := harness_code(exc)):
            tags["harness_code"] = code
            # One harness code is one bug, whatever session or path its message names.
            fingerprint = ["app-server-harness-error", method, code]
        elif isinstance(exc, UnreadableDataError):
            # One method is one bug, whatever stored field or index it names.
            fingerprint = ["app-server-unreadable-data", method]
        capture_sentry_exception(exc, fatal=False, tags=tags, fingerprint=fingerprint)

    async def _activate_backend(
        self,
        backend: SessionBackend,
        history_limit: int,
        *,
        announce_running_turn: bool = False,
    ) -> SessionReadResponse:
        params = SessionReadParams(
            session_id=backend.session_id, history=PageRequest(limit=history_limit)
        )
        if backend is self._backend_event_backend:
            snapshot = await backend.read(params)
            self._event_replay.register_session(
                backend.session_id, baseline_event_id=snapshot.last_event_id
            )
            return snapshot
        subscription = await backend.subscribe(params)
        previous = self._root
        self._set_root(backend)
        if previous is not None and previous is not backend:
            self._event_replay.discard_root(previous.session_id)
        self._event_replay.register_session(
            backend.session_id, baseline_event_id=subscription.snapshot.last_event_id
        )
        if self._open_sessions is not None and previous is not backend:
            self._open_sessions.note_opened()
        owner = self._activity_owner()
        self._root_owner = owner
        if (
            self._session_states is not None
            and owner is not None
            and isinstance(backend, FollowedBackend)
        ):
            backend_ref = weakref.ref(backend)

            async def _read_session() -> PublicSession | None:
                target = backend_ref()
                if target is None:
                    return None
                read = await target.read(
                    SessionReadParams(
                        session_id=target.session_id, history=None, turns=None
                    )
                )
                return read.state.session

            self._session_states.follow(
                backend.session_follower,
                followed_state(subscription.snapshot.state),
                owner,
                session=subscription.snapshot.state.session,
                read_session=_read_session,
            )
        self._configure_crash_reporting(backend)
        # The client treats a turn as running only after `turn/started`. Queue
        # that announcement before the forwarder, so recovered history updates
        # and token deltas cannot reach the client first and be discarded.
        if announce_running_turn:
            await self._announce_running_turn()
        await self._replace_backend_event_task(backend, subscription)
        if previous is not None and previous is not backend:
            try:
                await previous.shutdown()
            except Exception as exc:
                logger.warning(
                    "Failed to shut down previous session backend", exc_info=exc
                )
            finally:
                if previous.session_id != backend.session_id:
                    self._event_replay.discard_root(previous.session_id)
                if self._connector_catalog_service is not None:
                    self._connector_catalog_service.discard_session(previous.session_id)
        await self._replay_pending_backend_events(
            backend, subscription.snapshot.last_event_id
        )
        await self._flush_backend_events(backend)
        return subscription.snapshot

    async def _replace_backend_event_task(
        self, backend: SessionBackend, subscription: SessionEventSubscription
    ) -> None:
        previous = self._backend_event_task
        if previous is not None:
            previous.cancel()
            with suppress(asyncio.CancelledError):
                await previous
        task = asyncio.create_task(
            self._forward_backend_events(backend, subscription),
            name="vibe-backend-events",
        )
        self._backend_event_task = task
        self._backend_event_backend = backend
        task.add_done_callback(self._backend_event_finished)

    async def _forward_backend_events(
        self, backend: SessionBackend, subscription: SessionEventSubscription
    ) -> None:
        token = _FORWARDING_SOURCE.set((backend, backend.session_id))
        events = subscription.events
        try:
            async for envelope in events:
                await self._forward_backend_event(envelope)
        finally:
            _FORWARDING_SOURCE.reset(token)
            aclose = getattr(events, "aclose", None)
            if callable(aclose):
                await cast(Any, aclose)()

    async def _forward_backend_event(self, envelope: SessionBackendEvent) -> None:
        forwarding_source = _FORWARDING_SOURCE.get()
        if forwarding_source is not None:
            source_root, source_root_id = forwarding_source
        else:
            source_root = self._root
            source_root_id = source_root.session_id if source_root is not None else None
        if envelope.method == "turn/completed":
            self._idle_release.activity()
        if not envelope.child_session and isinstance(
            envelope.params, SessionUpdatedParams
        ):
            for operation in envelope.params.patch:
                if operation.path == "/archivedAt":
                    self._idle_release.archived(operation.value is not None)
                    self.notify_scheduled_loops_changed(envelope.params.session_id)
        if (
            envelope.child_session
            and not self._client_capabilities.child_session_events
        ) or (
            envelope.method == "turn/steered"
            and not self._client_capabilities.turn_steered
        ):
            return
        if isinstance(envelope.event, CallbackRequested):
            await self._deliver_callback(envelope.event.callback)
        elif isinstance(envelope.event, ConnectorAuthorizationRequiredEvent):
            await self._forward_connector_authorization(envelope.event)
        elif isinstance(envelope.event, MCPAuthorizationRequiredEvent):
            await self._forward_mcp_authorization(envelope.event)
        else:
            if envelope.method is None or envelope.params is None:
                raise RuntimeError(
                    "Session backend event has no Vibe notification mapping"
                )
            await self._route_notification(
                envelope.method,
                envelope.params,
                child_session=envelope.child_session,
                source_root=source_root,
                source_root_id=source_root_id,
            )
        if (
            envelope.method == "turn/completed"
            and envelope.session_id is not None
            and not envelope.child_session
        ):
            service = self._connector_catalog_service
            if service is not None:
                runtime_updated = await service.converge_pending_connector_candidate(
                    envelope.session_id, self._root
                )
                if runtime_updated is not None:
                    await self._route_notification("runtime/updated", runtime_updated)

    async def _forward_connector_authorization(
        self, event: ConnectorAuthorizationRequiredEvent
    ) -> None:
        service = self._connector_catalog_service
        if service is None or event.raw_connector_id is None or event.action is None:
            return
        authorization = await service.accept_auth_required(
            event.params,
            raw_connector_id=event.raw_connector_id,
            action=event.action,
            root=self._root,
            notify=self._notify,
        )
        if authorization is None:
            return
        try:
            await self._route_notification(
                "runtime/updated", authorization.runtime_updated
            )
            await self._route_notification(
                "connector_catalog/authRequired", event.params
            )
        except BaseException:
            authorization.release_reservation()
            raise
        authorization.start_broker()

    async def _forward_mcp_authorization(
        self, event: MCPAuthorizationRequiredEvent
    ) -> None:
        service = self._mcp_catalog_service
        if service is None:
            return
        runtime_updated = await service.accept_auth_required(event.params, self._root)
        if runtime_updated is None:
            return
        await self._route_notification("mcp_catalog/authRequired", event.params)
        await self._route_notification("runtime/updated", runtime_updated)

    def _backend_event_finished(self, task: asyncio.Task[None]) -> None:
        if self._backend_event_task is task:
            self._backend_event_task = None
            self._backend_event_backend = None
        if task.cancelled():
            return
        error = task.exception()
        if error is None or self._closed:
            return
        self._request_error = error
        if self._serve_task is not None:
            self._serve_task.cancel()

    async def _replay_pending_backend_events(
        self, backend: SessionBackend, snapshot_event_id: int
    ) -> None:
        pending = self._pending_notifications
        self._pending_notifications = []
        for notification in pending:
            params = notification.params
            if not isinstance(params, EventNotificationParams):
                self._pending_notifications.append(notification)
                continue
            if params.event_id <= snapshot_event_id:
                continue
            if not isinstance(backend, SessionBackendNotificationSink):
                self._pending_notifications.append(notification)
                continue
            if await backend.publish_notification(notification.method, params):
                await self._flush_backend_events(backend)
                continue
            self._pending_notifications.append(notification)

    @staticmethod
    async def _flush_backend_events(backend: SessionBackend) -> None:
        if isinstance(backend, SessionBackendEventDrain):
            await backend.flush_events()

    async def serve(self) -> None:
        transport = self._transport
        if transport is None:
            raise RuntimeError("App server has no transport to serve")
        await self.serve_connection(transport, close_on_disconnect=True)

    def _bind_transport(self, transport: JsonRpcTransport) -> None:
        self._transport = transport
        self._initialization = InitializationState.UNINITIALIZED
        self._client_info = None
        self._client_account = None
        self._client_instance = None
        self._client_capabilities = ClientCapabilities()
        self._platform_credentials = None
        self._credential_selection = None
        self._connection_attached = False
        self._attaching = False
        self._closing_client_hooks = False
        self._pending_notifications.clear()
        self._request_error = None
        self._last_request_id = None
        self._serve_task = asyncio.current_task()
        if isinstance(transport, ResyncingTransport):
            transport.on_resync(self._resend_open_callbacks_after_resync)

    async def serve_connection(
        self, transport: JsonRpcTransport, *, close_on_disconnect: bool
    ) -> None:
        async with self._connection_lock:
            if self._closed:
                raise RuntimeError("App server is closed")
            self._bind_transport(transport)
            try:
                async for raw_message in transport.messages():
                    message = self._parse_incoming_envelope(raw_message)
                    if message is None:
                        continue
                    if isinstance(message, ServerRequest):
                        # On receipt: a release names it for the client to
                        # tell which requests crossed it.
                        self._last_request_id = message.id
                        if message.method == "initialize":
                            await self._initialize_until_input_ends(transport, message)
                            continue
                        self._start_handling_request(message)
                        continue
                    if isinstance(message, Notification):
                        self._handle_notification(message)
                        continue
                    if self._settle_client_request_response(message):
                        continue
                    task = asyncio.create_task(self._handle_response(message))
                    self._request_tasks.add(task)
                    task.add_done_callback(self._request_finished)
                # The stream ended without a session/stop: the client is gone.
                self._on_stream_ended(
                    transport, close_on_disconnect=close_on_disconnect
                )
            except asyncio.CancelledError:
                if self._request_error is not None:
                    raise self._request_error
                # close() (e.g. on session/stop) cancels serving: a clean end.
                current = asyncio.current_task()
                if self._closed and current is not None and current.uncancel() == 0:
                    return
                raise
            finally:
                self._close_client_hooks("The client disconnected")
                if close_on_disconnect or (
                    self._closed and not self._shutdown_complete
                ):
                    # Also run close() on an in-process disconnect when
                    # session/stop already set _closed and exited before
                    # _after_response could call close(). close() itself is
                    # single-flight and non-retrying, matching the one-shot
                    # local-harness shutdown contract.
                    await self.close()
                else:
                    await self._detach_connection(transport)

    def _on_stream_ended(
        self, transport: JsonRpcTransport, *, close_on_disconnect: bool
    ) -> None:
        self._close_client_hooks("The client disconnected")
        host = self._runtime.session_backend_host_if_ready()
        if (
            close_on_disconnect
            and not self._closed
            and (
                not isinstance(transport, ClientLossAwareTransport)
                or transport.client_lost
            )
            and isinstance(host, SessionBackendHostClientLoss)
        ):
            host.mark_client_disconnected()

    async def close(self) -> None:
        async with self._close_lock:
            if self._shutdown_complete:
                return
            self._closed = True
            self._close_client_hooks("The app server closed")
            self._idle_release.stop()
            current = asyncio.current_task()
            serve_task = self._serve_task
            if serve_task is not None and serve_task is not current:
                serve_task.cancel()
            root = self._root
            self._closing_root = True
            closing = (
                self._open_sessions.closing(root.session_id)
                if self._open_sessions is not None and root is not None
                else nullcontext()
            )
            try:
                with closing:
                    # Before the session shutdown, which can take a while: no other
                    # channel's session may borrow from a client that is gone.
                    self._stop_lending("The app server closed")
                    # Before parking: the session's event forwarder must be gone before
                    # another channel attaches and reads the same event stream.
                    errors = await self._stop_background_tasks(current)
                    try:
                        await self._setup_oidc.close()
                    except BaseException as exc:
                        errors.append(exc)
                    await self._park_or_close_root(errors)
            finally:
                self._closing_root = False
            self._callback_deliveries.requests.clear()
            self._abandon_client_requests("The app server closed")
            self._abandon_platform_credential_requests("The app server closed")
            self._pending_notifications.clear()
            self._event_replay.clear()
            self._replay_attached_root_id = None
            self._connection_attached = False
            self._attaching = False
            transport = self._transport
            if transport is not None:
                try:
                    await transport.close()
                except BaseException as exc:
                    errors.append(exc)
            if self._owns_settled_callbacks:
                try:
                    await self._settled_callbacks.close()
                except BaseException as exc:
                    errors.append(exc)
            self._shutdown_complete = True
            if self._open_sessions is not None:
                self._open_sessions.remove_channel(self)
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise BaseExceptionGroup("App server shutdown failed", errors)

    async def _park_or_close_root(self, errors: list[BaseException]) -> None:
        if self._open_sessions is not None and self._compacting_root() is not None:
            await self._release_connection_claims(errors)
        if (
            isinstance(self._root, SessionBackendScheduledWork)
            and self._root.has_scheduled_loops
        ):
            await self._loop_handoff.check()
        if await self._park_running_session():
            self._closing_root = False
            self._tell_states_missed_while_closing()
            return
        await self._loop_handoff.stop()
        self._tell_states_missed_while_closing(parked=False)
        if self._cuts is not None and not self._stop_begun:
            await self._cuts.stopping(self._root, parked=False)
        try:
            await self._close_root()
        except BaseException as exc:
            errors.append(exc)

    def _tell_states_missed_while_closing(self, *, parked: bool = True) -> None:
        # From ``_closed`` until it is parked or closed, no channel held the
        # session: its owner is told now of a change made meanwhile, the one
        # that parked it or, closed, this channel's.
        root = self._root
        if self._session_states is None or root is None:
            return
        if parked:
            self._session_states.held_again(root.session_id)
        else:
            self._session_states.let_go(root.session_id)

    async def _loop_storage_root(self) -> Path | None:
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostStorageRoot):
            return None
        return await host.storage_root()

    async def _park_running_session(self) -> bool:
        if self._cuts is not None and self._cuts.drain is not None:
            return False
        if self._open_sessions is None or not self._park_on_close:
            return False
        # A root being deleted is not parked: another channel would resume a session the
        # delete is removing, and keep its adapter once the delete shut it down. The close
        # waits for the delete instead, so a delete that is then refused leaves the root
        # closed, not parked: a resume reopens it from disk, where a turn waiting on a
        # question waits again and a turn in a model call is stopped.
        if self._root is not None and any(
            root is self._root for root in self._backend_deletes.values()
        ):
            return False
        return await park_running_session(
            self, self._open_sessions, loop_handoff=self._loop_handoff
        )

    @asynccontextmanager
    async def _claim_opening(
        self, claimed: AsyncExitStack, session_id: str
    ) -> AsyncIterator[None]:
        """``_opening(session_id)``, left to ``claimed`` to end: past the
        backend's open, until the session is activated on this channel.
        """
        await claimed.enter_async_context(self._opening(session_id))
        yield

    def _opening(self, session_id: str) -> AbstractAsyncContextManager[None]:
        if self._open_sessions is None or self._left_turn_session == session_id:
            return nullcontext()
        # A holder opening its own session again is not refused for itself.
        return self._open_sessions.opening(session_id, asker=self)

    async def _attach_parked(
        self, params: SessionResumeParams
    ) -> SessionReadResponse | None:
        if self._open_sessions is None:
            return None
        if (
            self._enforces_ownership()
            and self._left_turn_session is None
            and params.viewing
            and self._open_sessions.parked(params.session_id)
        ):
            # Watching a background session is a take-over the shared server
            # does not offer yet: only taking it back is.
            raise no_holder(params.session_id)
        return await attach_parked(self, self._open_sessions, params)

    async def _let_go_of_root(self) -> None:
        """Stop the session this channel holds as a resume that replaces it
        does, keeping the channel's host: the session's events, lease and
        replay go, the states missed meanwhile and its loops are told. Before
        a take-back attaches a background session to this channel.

        The channel lets go of it before the first await: a request that
        comes after finds no session, and a resume of it from another
        connection waits until its lease is free.
        """
        root = self._root
        if root is None:
            return
        had_loops = (
            isinstance(root, SessionBackendScheduledWork) and root.has_scheduled_loops
        )
        defer_until = (
            root.unpersisted_defer_until
            if isinstance(root, SessionBackendLoopScheduling)
            else None
        )
        closing = (
            self._open_sessions.closing(root.session_id)
            if self._open_sessions is not None
            else nullcontext()
        )
        with closing:
            self._set_root(None)
            self._replay_attached_root_id = None
            backend_events = self._backend_event_task
            self._backend_event_task = None
            self._backend_event_backend = None
            try:
                if backend_events is not None:
                    await cancel_tasks(
                        [backend_events], label="replaced session events"
                    )
                await root.shutdown()
            except Exception as exc:
                logger.warning(
                    "Failed to shut down previous session backend", exc_info=exc
                )
            finally:
                self._event_replay.discard_root(root.session_id)
                if self._connector_catalog_service is not None:
                    self._connector_catalog_service.discard_session(root.session_id)
                if self._session_states is not None:
                    self._session_states.let_go(root.session_id)
        if had_loops:
            self.notify_scheduled_loops_changed(
                root.session_id, defer_until=defer_until
            )

    def _subscribe_artifacts(self) -> None:
        self._stop_artifact_subscription()
        host = self._session_backend_host
        if isinstance(host, SessionBackendHostArtifacts):
            self._unsubscribe_artifacts = host.subscribe_artifacts(
                self._send_notification_soon
            )

    async def _close_root(self) -> None:
        root = self._root
        previous_closing = self._closing_root
        self._closing_root = True
        closing = (
            self._open_sessions.closing(root.session_id)
            if self._open_sessions is not None and root is not None
            else nullcontext()
        )
        had_loops = (
            isinstance(root, SessionBackendScheduledWork) and root.has_scheduled_loops
        )
        defer_until = (
            root.unpersisted_defer_until
            if isinstance(root, SessionBackendLoopScheduling)
            else None
        )
        closed_session_id = root.session_id if root is not None else None
        try:
            with closing:
                async with self._lifecycle_transition():
                    root = self._root
                    if root is not None:
                        had_loops = had_loops or (
                            isinstance(root, SessionBackendScheduledWork)
                            and root.has_scheduled_loops
                        )
                        if isinstance(root, SessionBackendLoopScheduling):
                            defer_until = root.unpersisted_defer_until or defer_until
                        closed_session_id = root.session_id
                    try:
                        if self._held_requests:
                            await self._held_requests_drained.wait()
                        await self._drain_backend_deletes()
                        if (
                            host := self._runtime.session_backend_host_if_ready()
                        ) is not None:
                            await host.shutdown()
                    finally:
                        self._set_root(None)
                        self._replay_attached_root_id = None
                        if root is not None:
                            self._event_replay.discard_root(root.session_id)
                        if (
                            root is not None
                            and self._connector_catalog_service is not None
                        ):
                            self._connector_catalog_service.discard_session(
                                root.session_id
                            )
        finally:
            self._closing_root = previous_closing
            if had_loops and closed_session_id is not None:
                self.notify_scheduled_loops_changed(
                    closed_session_id, defer_until=defer_until
                )

    async def _drain_backend_deletes(self) -> None:
        if not self._backend_deletes:
            return
        # A delete whose client left finishes before the sessions close
        # under it. ``wait`` leaves it running if this close is cancelled.
        _, pending = await asyncio.wait(
            tuple(self._backend_deletes), timeout=_DELETE_DRAIN_SECONDS
        )
        if not pending:
            return
        logger.warning(
            "Cancelling %d session delete(s) still running after %ss",
            len(pending),
            _DELETE_DRAIN_SECONDS,
        )
        # Before the host shuts down under them. Cancelled before the
        # Host removed the root's folder, a delete resumes its
        # session's writes and the next delete finishes it; cancelled
        # after, the session is gone, and its subagents' plugin data
        # may be left behind.
        for task in pending:
            task.cancel()
        # A cancelled delete still waits for a removal already under
        # way; a stalled file system must not hold the close forever.
        _, stuck = await asyncio.wait(pending, timeout=_DELETE_CANCEL_SECONDS)
        if stuck:
            logger.warning(
                "Closing with %d cancelled session delete(s) still running", len(stuck)
            )

    async def _detach_connection(self, transport: JsonRpcTransport) -> None:
        if self._transport is not transport:
            return
        if self._closed:
            return
        self._close_client_hooks("The client disconnected")
        # Its views left with it.
        self._idle_release.stop()
        # A reconnectable connection also drops its selection below: only a
        # closed channel (``close``) keeps one its parked sessions borrow with.
        self._stop_lending("The client disconnected")
        errors = await self._stop_request_tasks(asyncio.current_task())
        try:
            await self._setup_oidc.close()
        except BaseException as exc:
            errors.append(exc)
        await self._release_connection_claims(errors)
        self._callback_deliveries.requests.clear()
        self._abandon_client_requests("The client disconnected")
        self._abandon_platform_credential_requests("The client disconnected")
        self._pending_notifications.clear()
        self._event_replay.clear()
        self._replay_attached_root_id = None
        self._connection_attached = False
        self._attaching = False
        self._transport = None
        self._serve_task = None
        self._initialization = InitializationState.UNINITIALIZED
        self._client_info = None
        self._client_account = None
        self._client_instance = None
        self._client_capabilities = ClientCapabilities()
        self._platform_credentials = None
        self._credential_selection = None
        if self._configure_client_hooks is not None:
            self._configure_client_hooks([], _ConnectionClientHookRunner(self._link))
        try:
            await transport.close()
        except BaseException as exc:
            errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("App-server connection cleanup failed", errors)

    async def _release_connection_claims(self, errors: list[BaseException]) -> None:
        if isinstance(self._root, SessionBackendQueuedTurnEditing):
            try:
                await self._root.abandon_active_queued_turn_edit()
            except BaseException as exc:
                errors.append(exc)
        if (
            isinstance(self._root, SessionBackendCompactionWork)
            and self._root.compacting
        ):
            try:
                await self._root.abandon_compaction_reply()
            except BaseException as exc:
                errors.append(exc)

    async def _stop_background_tasks(
        self, current: asyncio.Task[object] | None
    ) -> list[BaseException]:
        tasks = [task for task in self._request_tasks if task is not current]
        tasks.extend(self._leases.take())
        tasks.extend(self._vibe_bot.close())
        self._stop_artifact_subscription()
        self._stop_storage_updates_now()
        self._stop_process_subscriptions()
        self._stop_session_states_now()
        backend_events = self._backend_event_task
        self._backend_event_task = None
        self._backend_event_backend = None
        if backend_events is not None and backend_events is not current:
            tasks.append(backend_events)
        tasks.extend(self._crash_reporting_tasks)
        errors = await cancel_tasks(tasks, label="app-server background")
        try:
            await self._vibe_bot.aclose_tools()
        except Exception as exc:
            errors.append(exc)
        if self._local_mcp_tools is not None:
            try:
                await self._local_mcp_tools.aclose()
            except Exception as exc:
                errors.append(exc)
        host = self._runtime.session_backend_host_if_ready()
        if isinstance(host, SessionBackendHostBackgroundTasks):
            errors.extend(await host.stop_background_tasks(current))
        return errors

    async def _stop_request_tasks(
        self, current: asyncio.Task[object] | None
    ) -> list[BaseException]:
        tasks = [task for task in self._request_tasks if task is not current]
        tasks.extend(self._leases.take())
        tasks.extend(self._vibe_bot.close())
        self._stop_artifact_subscription()
        self._stop_storage_updates_now()
        self._stop_process_subscriptions()
        self._stop_session_states_now()
        backend_events = self._backend_event_task
        self._backend_event_task = None
        self._backend_event_backend = None
        if backend_events is not None and backend_events is not current:
            tasks.append(backend_events)
        errors = await cancel_tasks(tasks, label="app-server request")
        try:
            await self._vibe_bot.drop_tools()
        except Exception as exc:
            errors.append(exc)
        if self._local_mcp_tools is not None:
            try:
                await self._local_mcp_tools.drop_runtime()
            except Exception as exc:
                errors.append(exc)
        return errors

    def _start_handling_request(self, message: ServerRequest) -> None:
        task = asyncio.create_task(self._handle_request(message))
        self._request_tasks.add(task)
        task.add_done_callback(self._request_finished)
        if message.method in _TURN_WORK_METHODS:
            # Counted on receipt: a take-back that checks the connection's
            # session sees a turn request not yet registered on it.
            self.turn_requests_in_flight += 1
            task.add_done_callback(self._turn_request_finished)

    def _turn_request_finished(self, _task: asyncio.Task[None]) -> None:
        self.turn_requests_in_flight -= 1

    def _request_finished(self, task: asyncio.Task[None]) -> None:
        self._request_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is None or self._closed:
            return
        self._request_error = error
        if self._serve_task is not None:
            self._serve_task.cancel()

    async def _initialize_until_input_ends(
        self, transport: JsonRpcTransport, request: ServerRequest
    ) -> None:
        """Handle ``initialize`` inline, since no request may overtake it, but
        give it up when the transport's input ends first (the server stops):
        a client folder still resolving must not hold the stop until the
        process's exit deadline. The serving then ends, as its input has.
        """
        if not isinstance(transport, InputEndingTransport):
            await self._handle_request(request)
            return
        handling = asyncio.ensure_future(self._handle_request(request))
        ended = asyncio.ensure_future(transport.input_ended())
        try:
            await asyncio.wait((handling, ended), return_when=asyncio.FIRST_COMPLETED)
        finally:
            ended.cancel()
            if not handling.done():
                handling.cancel()
                await asyncio.wait((handling,))
        if not handling.cancelled():
            handling.result()

    async def _handle_request(self, request: ServerRequest) -> None:
        if request.method in _SESSION_ATTACHMENT_CANDIDATES:
            async with self._attachment_lock:
                await self._handle_request_once(request)
            return
        await self._handle_request_once(request)

    def _api_key_policy(
        self, request: ServerRequest | None = None
    ) -> AbstractContextManager[None]:
        """Connection-scoped CLI OIDC and ambient ``MISTRAL_API_KEY`` policy.

        Desktop and host-authenticated connections never consult the CLI OIDC
        keyring or ambient ``MISTRAL_API_KEY`` (env or keyring), even when a
        helper calls ``resolve_api_key`` directly. CLI connections bound to
        API-key mode disable CLI OIDC so another CLI's setup cannot hijack
        them while still reading API keys normally.

        ``initialize`` peeks at wire params because connection identity is
        stored inside that handler, so the first request cannot rely on
        ``_client_info`` / ``_platform_credentials`` alone.

        The VS Code extension's app-server is the one desktop process that
        does read the ambient key: its spawn sets
        ``VIBE_EXTENSION_KEY_FALLBACK`` and its sign-in persists a plain key
        as the credential, so both gates stay open for it. That env var is
        the interim recognition — the extension declares ``entrypoint:
        "desktop"`` until VEXT-412 gives it its own ``"vscode"`` entrypoint,
        after which these gates key on ``clientInfo`` instead of the spawn
        environment.

        It also carries the environment the client sent, which replaces the
        process environment for everything the connection runs.
        """
        init_capabilities = (
            request.params.get("capabilities")
            if request is not None and request.method == "initialize"
            else None
        )
        host_authenticated = self._platform_credentials is not None or (
            isinstance(init_capabilities, dict)
            and init_capabilities.get("platformCredentials") is not None
        )
        desktop_entrypoint = (
            self._client_info is not None and self._client_info.entrypoint == "desktop"
        ) or (
            request is not None
            and request.method == "initialize"
            and _initialize_requests_desktop_isolation(request.params)
        )
        if host_authenticated or (
            desktop_entrypoint and not _uses_extension_oidc(MISTRAL_API_KEY_ENV)
        ):
            return connection_api_key_policy(
                allow_cli_oidc=False,
                allow_ambient_mistral_api_key=False,
                environment=self._environment,
            )
        if (
            self._credential_selection is not None
            and self._credential_selection.cli_mechanism is AuthMechanism.API_KEY
        ):
            return connection_api_key_policy(
                allow_cli_oidc=False,
                allow_ambient_mistral_api_key=True,
                environment=self._environment,
            )
        return connection_api_key_policy(
            allow_cli_oidc=True,
            cli_oidc_bound=self._credential_selection is not None
            and self._credential_selection.uses_cli_oidc(),
            allow_ambient_mistral_api_key=True,
            environment=self._environment,
        )

    async def _handle_request_once(self, request: ServerRequest) -> None:
        self._idle_release.requested(request.method)
        was_attached = self._connection_attached
        attachment_candidate = request.method in _SESSION_ATTACHMENT_CANDIDATES
        if attachment_candidate:
            self._begin_attachment()
        with self._api_key_policy(request):
            with store_read_caller(request.method):
                outcome = await self._dispatch_or_error(request)
            if request.method == "session/list" and _lists_sessions(request.params):
                self._first_listing_answered.set()
            if isinstance(outcome, _ErrorDispatch):
                try:
                    await self._send_error(request.id, outcome.error)
                except BaseException:
                    if outcome.on_response_abandoned is not None:
                        outcome.on_response_abandoned()
                    if attachment_candidate:
                        await self._finish_attachment(was_attached)
                    raise
                if attachment_candidate:
                    await self._finish_attachment(was_attached)
                if outcome.after_response is not None:
                    outcome.after_response()
                # A stop refused for a session another connection holds
                # leaves this connection, and its own session, as they are.
                if request.method == "session/stop" and not is_ownership_refusal(
                    outcome.error.data
                ):
                    await self.close()
                return
            if attachment_candidate and (outcome.session_attached or was_attached):
                self._commit_replay_attachment()
            try:
                await self._send({
                    "jsonrpc": "2.0",
                    "id": request.id,
                    "result": outcome.response.model_dump(mode="json", by_alias=True),
                })
            except BaseException:
                if outcome.on_response_abandoned is not None:
                    outcome.on_response_abandoned()
                if attachment_candidate:
                    await self._finish_attachment(was_attached)
                raise
            if attachment_candidate:
                await self._finish_attachment(outcome.session_attached or was_attached)
            await self._after_response(request, outcome)

    def _begin_attachment(self) -> None:
        self._attaching = True
        self._connection_attached = False
        self._pending_notifications.clear()
        self._callback_deliveries.sent_since_attach.clear()

    def _commit_replay_attachment(self) -> None:
        """Publish replay scope before writing the attach reply so an immediate
        concurrent ``events/read`` never races ahead of ``_finish_attachment``.
        """
        current_root = self._root
        self._replay_attached_root_id = (
            current_root.session_id if current_root is not None else None
        )
        for notification in self._pending_notifications:
            self._record_replay_event(
                notification.method,
                notification.params,
                child_session=notification.child_session,
                source_root=notification.source_root,
                source_root_id=notification.root_session_id,
            )

    async def _finish_attachment(self, attached: bool) -> None:
        if not attached:
            self._pending_notifications.clear()
            self._replay_attached_root_id = None
            self._event_replay.clear()
            self._attaching = False
            self._connection_attached = False
            return
        current_root = self._root
        self._replay_attached_root_id = (
            current_root.session_id if current_root is not None else None
        )
        while self._pending_notifications:
            pending = self._pending_notifications
            self._pending_notifications = []
            for notification in pending:
                self._record_replay_event(
                    notification.method,
                    notification.params,
                    child_session=notification.child_session,
                    source_root=notification.source_root,
                    source_root_id=notification.root_session_id,
                )
            for notification in pending:
                await self._send_notification(notification.method, notification.params)
        self._attaching = False
        self._connection_attached = True

    async def _dispatch_or_error(
        self, request: ServerRequest
    ) -> DispatchResult | _ErrorDispatch:
        try:
            if request.method == "initialize":
                return DispatchResult(await self._initialize(request.params))
            if self._initialization is not InitializationState.INITIALIZED:
                raise RequestFailure(
                    ProtocolErrorCode.NOT_INITIALIZED,
                    "initialize must be the first request",
                )
            refusal = await self._ownership_refusal(request.method, request.params)
            if refusal is not None:
                raise refusal
            try:
                dispatched = await self._dispatch_request(
                    request.method, request.params
                )
            except Exception as exc:
                if (denied := vibe_home_access_denied(exc)) is None:
                    raise
                raise denied from exc
            if dispatched.session_attached and not dispatched.callbacks_checked:
                await self._validate_open_callback_capabilities(request.method)
            return dispatched
        except (RequestFailure, SessionBackendError) as exc:
            if isinstance(exc, SessionBackendError) and _is_unexpected(exc):
                self._report_dispatch_error(request.method, exc)
            if isinstance(exc, SessionBackendError) and _is_plugin_pin_refusal(exc):
                logger.warning("Plugin restore failed in %s: %s", request.method, exc)
            if isinstance(exc.__cause__, ValidationError):
                logger.warning(
                    "Rejected %s: invalid request parameters: %s",
                    request.method,
                    format_invalid_params_issues(exc.data) or "<no field detail>",
                )
            return _ErrorDispatch(
                ProtocolError(code=exc.code, message=str(exc), data=exc.data),
                after_response=(
                    exc.after_response if isinstance(exc, SessionBackendError) else None
                ),
                on_response_abandoned=(
                    exc.on_response_abandoned
                    if isinstance(exc, SessionBackendError)
                    else None
                ),
            )
        except ValidationError as exc:
            # Request parameters fail as RequestFailure (validate_params): this
            # is data the server stored or read, and its message quotes values.
            failure = _without_values(exc)
            logger.error("Unreadable data dispatching %s: %s", request.method, failure)
            self._report_dispatch_error(request.method, failure)
            return _ErrorDispatch(
                ProtocolError(
                    code=ProtocolErrorCode.INTERNAL_ERROR,
                    message=UNREADABLE_DATA_MESSAGE,
                    data={"exceptionType": type(exc).__name__},
                )
            )
        except Exception as exc:
            logger.exception("Unhandled error dispatching %s", request.method)
            self._report_dispatch_error(request.method, exc)
            return _ErrorDispatch(
                ProtocolError(
                    code=ProtocolErrorCode.INTERNAL_ERROR,
                    message=str(exc),
                    # The message names paths and values; the type lets a client
                    # group the failures by cause.
                    data={"exceptionType": type(exc).__name__},
                )
            )

    async def _after_response(
        self, request: ServerRequest, dispatched: DispatchResult
    ) -> None:
        if request.method == "callback/result":
            result = request.params.get("result")
            callback_id = result.get("callbackId") if isinstance(result, dict) else None
            if isinstance(callback_id, str):
                self._mark_callback_answered(callback_id)
        if dispatched.after_response is not None:
            dispatched.after_response()
        if dispatched.session_attached:
            if request.method in _RUNNING_TURN_ANNOUNCEMENT_METHODS:
                await self._wait_for_running_turn_announcement()
            await self._redeliver_open_callbacks(request.method)
        if dispatched.runtime_updated and self._root is not None:
            if not isinstance(self._root, SessionBackendRuntimeView):
                raise RuntimeError(
                    "The selected backend cannot project its runtime state"
                )
            await self._notify("runtime/updated", self._root.runtime_updated_params())
        if request.method == "session/stop":
            await self.close()

    async def _dispatch_request(  # noqa: PLR0911, PLR0912 - explicit route ownership
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        if method not in SERVER_METHODS:
            raise method_not_found(method)
        if method.startswith("setup/oidc-"):
            result = await self._dispatch_setup_oidc(method, raw_params)
            runtime_updated = (
                isinstance(result, OidcSelectTenantResponse)
                and result.runtime is not None
            )
            return DispatchResult(result, runtime_updated=runtime_updated)
        if method == "setup/logout":
            return await self._dispatch_setup_logout(raw_params)
        if method.startswith("setup/browser-sign-in-"):
            return DispatchResult(
                await self._setup_browser_sign_in.dispatch(method, raw_params)
            )
        if method == "platformCredentials/headers":
            from vibe.app_server._platform_credential_headers import (
                platform_credential_headers,
            )

            return DispatchResult(
                await platform_credential_headers(
                    raw_params,
                    client=self._client_info,
                    desktop_credentials=self._platform_credentials is not None,
                    credentials=self.platform_credentials,
                    uses_cli_oidc_connection=(
                        self._credential_selection.uses_cli_oidc(MISTRAL_API_KEY_ENV)
                        if self._credential_selection is not None
                        else None
                    ),
                )
            )
        if method == "loops/preview":
            from vibe.app_server._loop_preview import preview_loop

            return DispatchResult(preview_loop(raw_params))
        if method == "events/read":
            return self._events_read(raw_params)
        if method == "session/view":
            return self._view(raw_params)
        if method == "session/clientLoss/update":
            return self._update_client_loss(raw_params)
        if method in {"session/leftTurns/read", "session/leftTurns/interrupt"}:
            return await self._dispatch_left_turns(method, raw_params)
        if method in {"session/turnsInFlight/read", "session/turnsInFlight/interrupt"}:
            return await self._dispatch_turns_in_flight(method, raw_params)
        if method == "session/pendingCallbacks/read":
            read_params = validate_params(PendingCallbacksReadParams, raw_params)
            return DispatchResult(await self._read_pending_callbacks(read_params))
        if method == "session/pendingCallback/answer":
            answer = validate_params(
                PendingCallbackAnswerParams, raw_params, strict=True
            )
            return DispatchResult(await self._answer_pending_callback(answer))
        if method == "imports/discover":
            validate_params(ImportDiscoveryParams, raw_params)
            return await self._require_imports().discover()
        if method == "imports/start":
            params = validate_params(ImportJobStartParams, raw_params)
            return await self._require_imports().start(
                params.harnesses, notify=self._route_notification
            )
        if method == "imports/read":
            params = validate_params(ImportJobReadParams, raw_params)
            return await self._require_imports().read(
                params.after_event_id, params.wait_ms
            )
        if method in VIBE_BOT_METHODS:
            return DispatchResult(await self._vibe_bot.dispatch(method, raw_params))
        if method in LOCAL_MCP_METHODS:
            return DispatchResult(await self._dispatch_local_mcp(method, raw_params))
        if method.startswith((
            "storage/usage/",
            "storage/leftovers/",
            "storage/sessions/",
        )):
            return await self._dispatch_storage_usage(method, raw_params)
        if self._mcp_catalog_service is not None and self._mcp_catalog_service.handles(
            method
        ):
            return await self._mcp_catalog_service.dispatch(
                method,
                raw_params,
                root=self._root,
                notify=self._notify,
                desktop_client_info=self._desktop_mcp_client_info,
            )
        if (
            self._connector_catalog_service is not None
            and self._connector_catalog_service.handles(method)
        ):
            return await self._connector_catalog_service.dispatch(
                method, raw_params, root=self._root, notify=self._route_notification
            )
        if (
            self._plugin_catalog_service is not None
            and self._plugin_catalog_service.handles(method)
        ):
            return await self._plugin_catalog_service.dispatch(
                method, raw_params, root=self._root
            )
        if method in {
            "commands/list",
            "config/browser_domains/allow",
            "config/schema",
            "diagnostics/logLevel/read",
            "config/pr_automations/read",
            "config/pr_automations/update",
            "config/telemetry/read",
            "config/telemetry/update",
            "hooks/delete",
            "hooks/list",
            "hooks/save",
            "plugins/local/details",
            "plugins/local/list",
            "plugins/local/setEnabled",
            *LOCAL_PROJECT_METHODS,
            *PROJECT_LINK_METHODS,
            "session/history/get",
            "setup/auth-status",
            "setup/sign-out",
            "setup/load-credential",
            "setup/status",
            "setup/store-credential",
            "setup/submit-choices",
            "skills/local/delete",
            "skills/local/list",
            "skills/local/read",
            "skills/local/setEnabled",
            "skills/local/write",
            "workspace/git/checkouts",
            "workspace/git/worktrees/auto/update",
            "workspace/git/worktrees/limit/update",
            "workspace/git/worktrees/list",
            "workspace/git/worktrees/prune",
            "workspace/git/worktrees/remove",
            "workspace/trust/folders/add",
            "workspace/trust/folders/inspect",
            "workspace/trust/folders/list",
            "workspace/trust/folders/update",
            "workspace/trust/status",
            "workspace/trust/untrustedConfig",
        }:
            # The attached session is the caller; its own worktree holder does
            # not count as in use for the worktree-remove questions it asks.
            # The setup methods are session-less by construction: the wizard
            # runs before any session, so they never build or read a runtime.
            api_key_selected = False

            def _on_store_auth_selected(
                mechanism: AuthMechanism,
            ) -> AuthMechanism | None:
                nonlocal api_key_selected
                bound = self._select_connection_auth_mechanism(mechanism)
                if bound is AuthMechanism.API_KEY:
                    api_key_selected = True
                return bound

            result = await self._host_handler.dispatch(
                method,
                raw_params,
                session_id=self._root.session_id if self._root is not None else None,
                worktree_trust_store=(
                    self._root.worktree_trust_store
                    if method == "workspace/git/worktrees/remove"
                    and isinstance(self._root, SessionBackendWorktreeTrust)
                    else None
                ),
                client_info=self._initialized_client_info(),
                supported_plugin_parts=self._client_capabilities.supported_plugin_parts(),
                on_auth_mechanism_selected=(
                    _on_store_auth_selected
                    if method == "setup/store-credential"
                    else None
                ),
                desktop_credentials=self._platform_credentials is not None,
                auth_context=(
                    SetupAuthContext(
                        environment=(
                            None
                            if self._environment is None
                            else self._environment.vars
                        ),
                        on_auth_telemetry=self._connection_auth_telemetry,
                        on_oidc_sign_out=self._sign_out_cli_oidc,
                        on_oidc_sign_out_complete=self._complete_oidc_sign_out,
                        on_api_key_sign_out_complete=self._complete_api_key_sign_out,
                    )
                    if method in {"setup/auth-status", "setup/sign-out", "setup/status"}
                    else None
                ),
            )
            if isinstance(result.response, SetupStoreCredentialResponse):
                await self._credential_stored(
                    result.response, api_key_selected=api_key_selected
                )
            return result
        if method == "session/delete":
            return await self._delete_session(raw_params)
        if method in {
            "session/lease/subscribe",
            "session/states/subscribe",
            "artifacts/subscribe",
            "config/subscribe",
            "session/stored/subscribe",
        }:
            return await self._subscribe(method, raw_params)
        if _omits_session_id(method, raw_params):
            # The attached session, if any, tells the config reads the
            # connection's own session is already fetching what they would.
            return await self._host_handler.dispatch(
                method,
                raw_params,
                session_id=self._root.session_id if self._root is not None else None,
                client_info=self._client_info,
            )
        if method == "session/stop":
            return await self._dispatch_session_stop(raw_params)
        if self._root is None:
            return await self._dispatch_without_root(method, raw_params)
        return await self._dispatch_to_root(method, raw_params)

    async def _dispatch_session_stop(
        self, raw_params: dict[str, Any]
    ) -> DispatchResult:
        if self._enforces_ownership():
            # Even if the stop fails or a pipelined update arrives, the
            # connection must not park the session when it closes.
            self._park_on_close = False
            self._stop_begun = True
        if self._root is None:
            # A stop between roots can wait for a take-back and succeed on
            # the incoming session. Close it before replying, as below.
            result = await self._dispatch_without_root("session/stop", raw_params)
            session_id = named_session(raw_params)
            if session_id is None or not self.holds_session(session_id):
                return result
        else:
            result = await self._dispatch_to_root("session/stop", raw_params)
        await self._close_attached_runtime()
        return result

    def _update_client_loss(self, raw_params: dict[str, Any]) -> DispatchResult:
        """The connection's keep-running switch, read when it ends without
        ``session/stop``. Only the shared server has it: the ownership rule
        refused any connection but the holder already. In a multiplexed
        process a running session parks when its channel closes, on a private
        server it stops, whatever the switch says.
        """
        params = validate_params(SessionClientLossUpdateParams, raw_params, strict=True)
        if not self._enforces_ownership() or self._stop_begun:
            # Once a ``session/stop`` began on the connection, nothing keeps
            # its session running: an update after it is answered and ignored.
            return DispatchResult(EmptyResponse())
        # As a request naming a session the connection does not hold is
        # refused: before any session, then for another one.
        if self._root is None:
            raise RequestFailure(ProtocolErrorCode.CONFLICT, _NO_SESSION_MESSAGE)
        if self._attached_root(params.session_id) is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"Session not found: {params.session_id}"
            )
        self._park_on_close = params.keep_running
        return DispatchResult(EmptyResponse())

    def _events_read(self, raw_params: dict[str, Any]) -> DispatchResult:
        """Serve bounded in-memory replay of sequenced session notifications."""
        params = validate_params(EventsReadParams, raw_params)
        attached_root_id = (
            self._replay_attached_root_id
            if self._root is not None
            and self._replay_attached_root_id == self._root.session_id
            else None
        )
        return DispatchResult(
            response=self._event_replay.read(params, attached_root_id=attached_root_id)
        )

    async def _close_attached_runtime(self) -> None:
        self._closed = True
        self._close_client_hooks("The app server closed")
        if self._cuts is not None:
            await self._cuts.recovered(self._root)
        errors = await self._stop_background_tasks(asyncio.current_task())
        try:
            await self._close_root()
        except BaseException as exc:
            errors.append(exc)
        for exc in errors:
            if isinstance(exc, TaskCancelTimeoutError):
                # The session is closed: only the stuck tasks outlive it.
                _report_stuck_tasks(exc)
        errors = [e for e in errors if not isinstance(e, TaskCancelTimeoutError)]
        raise_if_cancelled(errors)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("App-server session shutdown failed", errors)

    @asynccontextmanager
    async def _held_for_delete(self, session_id: str) -> AsyncIterator[None]:
        """A delete holds the session as the process's own resumes do: one
        under way is waited for, and one asked meanwhile finds it gone. A
        session kept open only for its loops is closed first.
        """
        sessions = self._open_sessions
        if sessions is None:
            yield
            return
        claim = await sessions.begin_resume(session_id)
        try:
            await close_parked_for_delete(sessions, session_id)
            yield
        finally:
            sessions.end_resume(session_id, claim)

    async def _delete_session(self, raw_params: dict[str, Any]) -> DispatchResult:
        """``session/delete``, then its worktrees, best effort: the answer
        stays ``EmptyResponse`` whatever the worktree removal does.
        """
        result = await self._delete_session_now(raw_params)
        session_id = validate_params(SessionDeleteParams, raw_params).session_id
        self._event_replay.discard_root(session_id)
        self.notify_scheduled_loops_changed(session_id)
        await self._remove_deleted_worktrees([session_id])
        return result

    async def _remove_deleted_worktrees(
        self, deleted: list[str]
    ) -> DeletedSessionsWorktrees:
        """The worktrees the deleted sessions leave unused, removed by the one
        rule on delete; failures logged and reported kept, never raised.
        """
        if not deleted:
            return DeletedSessionsWorktrees()
        try:
            return await asyncio.to_thread(
                remove_deleted_sessions_worktrees,
                deleted,
                self._host_handler.harness_trust_store(),
            )
        # Broad: the sessions are already deleted; the delete must still answer.
        except Exception:
            logger.warning(
                "Failed to remove deleted sessions' worktrees", exc_info=True
            )
            return DeletedSessionsWorktrees()

    async def _delete_session_now(self, raw_params: dict[str, Any]) -> DispatchResult:
        params = validate_params(SessionDeleteParams, raw_params)
        root = self._root
        if root is not None and params.session_id == root.session_id:
            # Nothing awaits between this check and the delete registering in
            # ``_backend_deletes``, so no compaction can start in between.
            self._require_replaceable_root()
            return await self._delete_held_session(params)
        async with self._held_for_delete(params.session_id):
            # Under ownership, checked again once the waits are over: another
            # channel's open under way may hold the session by then.
            refusal = await self._ownership_refusal("session/delete", raw_params)
            if refusal is not None:
                raise refusal
            return await self._delete_held_session(params)

    async def _delete_held_session(self, params: SessionDeleteParams) -> DispatchResult:
        """The delete itself, once nothing else of the process holds the
        session: this channel's own root, or one ``_held_for_delete`` holds.
        """
        raw_params = params.model_dump(mode="json", by_alias=True, exclude_none=True)
        root = self._root
        is_root = root is not None and params.session_id == root.session_id
        references_child = isinstance(
            root, SessionBackendChildSessionIndex
        ) and root.references_child(params.session_id)
        if isinstance(self._session_backend_host, SessionBackendHostDelete):
            # Shielded: a client that disconnects mid-delete loses only the
            # answer. Cut short, the Host's deletion could stop halfway, the
            # session's sidecar writes and plugin data outlive it, and the
            # connection stay attached to a session that is gone.
            task = asyncio.create_task(
                self._delete_from_backend_host(
                    self._session_backend_host,
                    params,
                    deleted_root=root if is_root else None,
                )
            )
            self._backend_deletes[task] = root if is_root else None
            task.add_done_callback(
                functools.partial(self._backend_delete_finished, params.session_id)
            )
            return await asyncio.shield(task)
        if is_root or references_child:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT, "Deleting a live session is not supported"
            )
        result = await self._host_handler.dispatch("session/delete", raw_params)
        await self._forget_settled_callbacks(params.session_id)
        await asyncio.to_thread(touch_stale_marker)
        return result

    @functools.cached_property
    def _backend_deletes(
        self,
    ) -> dict[asyncio.Task[DispatchResult], SessionBackend | None]:
        """Session deletes, which finish even when their request is cancelled, each with the
        attached root it deletes, if any. That root refuses manual compaction
        until its delete finishes.
        """
        return {}

    def _backend_delete_finished(
        self, session_id: str, task: asyncio.Task[DispatchResult]
    ) -> None:
        self._backend_deletes.pop(task, None)
        # Its request may be gone: a fault would otherwise go unseen. A refusal
        # is the client's answer, and the adapter logs the Host's; this covers a
        # fault elsewhere, such as in the detach.
        if task.cancelled() or (error := task.exception()) is None:
            return
        if isinstance(error, (SessionBackendError, RequestFailure)):
            return
        logger.warning(
            "Session delete failed: session_id=%s", session_id, exc_info=error
        )

    async def _delete_from_backend_host(
        self,
        host: SessionBackendHostDelete,
        params: SessionDeleteParams,
        *,
        deleted_root: SessionBackend | None,
    ) -> DispatchResult:
        response = await host.delete(params)
        # Only while the deleted root is still attached: a client that left and
        # came back meanwhile may have opened another session. The check and
        # the detach run with no await between them, so a session attached
        # meanwhile is never the one detached; the lifecycle lock is not taken,
        # as a close holds it while it waits for this delete.
        if deleted_root is not None and self._root is deleted_root:
            await self._detach_deleted_root(params.session_id)
        await self._forget_settled_callbacks(params.session_id)
        # In the task, not the request: a client that left still gets the
        # storage panel refreshed.
        await asyncio.to_thread(touch_stale_marker)
        return DispatchResult(response=response)

    async def _detach_deleted_root(self, session_id: str) -> None:
        self._idle_release.stop()
        backend_events = self._backend_event_task
        self._backend_event_task = None
        self._backend_event_backend = None
        self._set_root(None)
        self._replay_attached_root_id = None
        self._event_replay.discard_root(session_id)
        self._callback_deliveries.requests.clear()
        if self._connector_catalog_service is not None:
            self._connector_catalog_service.discard_session(session_id)
        if backend_events is not None:
            await cancel_tasks([backend_events], label="deleted session events")

    async def _dispatch_without_root(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        if method in {"session/start", "session/resume", "session/continue"}:
            return await self._open_initial_session(method, raw_params)
        if result := await self._dispatch_backend_host_operation(method, raw_params):
            return result
        if method == "session/history/list":
            return await self._dispatch_stored_session(method, raw_params)
        if self._host_handler.handles(method):
            return await self._host_handler.dispatch(
                method, raw_params, client_info=self._client_info
            )
        return await self._open_initial_session(method, raw_params)

    async def _dispatch_to_root(
        self, method: str, raw_params: dict[str, Any], *, from_held: bool = False
    ) -> DispatchResult:
        root = self._root
        if root is None:
            raise RuntimeError("Root session closed while dispatching a request")
        host_result = await self._dispatch_backend_host_operation(
            method, raw_params, publish_started_archives=not from_held
        )
        if host_result is not None:
            return host_result
        root.guard_request()
        if method == "session/compact":
            # Nothing awaits between this check and the compaction registering
            # on root, so no replacement can start in between.
            self._require_compactable_root()
        backend_result = await self._dispatch_backend_operation(
            root, method, raw_params
        )
        if backend_result is not None:
            try:
                if not backend_result.events_flushed:
                    await self._flush_backend_events(root)
            except BaseException:
                # The response never reached the writer. Don't leave events
                # waiting for an acknowledgement that cannot arrive.
                if backend_result.on_response_abandoned is not None:
                    backend_result.on_response_abandoned()
                raise
            return backend_result
        if method in _SESSION_BACKEND_METHODS:
            raise RuntimeError(f"Session backend method was not routed: {method}")
        if not isinstance(root, SessionBackendExtension):
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                f"The selected session backend does not support {method}",
            )
        previous_session_id = root.session_id
        try:
            result = await root.dispatch_extension(method, raw_params)
        except SessionBackendError as exc:
            if exc.code is ProtocolErrorCode.NOT_FOUND and method in {
                "session/read",
                "session/history/list",
            }:
                return await self._dispatch_stored_session(method, raw_params)
            raise
        if result.session_attached and root.session_id != previous_session_id:
            self._event_replay.discard_root(previous_session_id)
            subscription = await root.subscribe(
                SessionReadParams(
                    session_id=root.session_id, history=PageRequest(limit=200)
                )
            )
            self._event_replay.register_session(
                root.session_id, baseline_event_id=subscription.snapshot.last_event_id
            )
            await self._replace_backend_event_task(root, subscription)
            await self._replay_pending_backend_events(
                root, subscription.snapshot.last_event_id
            )
        await self._flush_backend_events(root)
        return result

    async def _dispatch_stored_session(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        host = self._session_backend_host
        if method == "session/history/list" and isinstance(
            host, SessionBackendHostHistoryList
        ):
            try:
                return DispatchResult(
                    await host.list_history(
                        validate_params(SessionHistoryListParams, raw_params)
                    )
                )
            except SessionBackendError as exc:
                if exc.code is not ProtocolErrorCode.NOT_FOUND:
                    raise
        return await self._host_handler.dispatch(method, raw_params)

    async def _dispatch_backend_host_operation(  # noqa: PLR0911 - explicit route ownership
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        route_held: bool = True,
        publish_started_archives: bool = True,
    ) -> DispatchResult | None:
        if method in {
            "session/list",
            "session/read",
            "config/read",
            "session/cut/read",
        }:
            return await self._dispatch_backend_host_read(method, raw_params)
        # The artifacts namespace is session-scoped but answers without a
        # runtime: a stored session reads, marks viewed and syncs its persisted
        # metadata, so a connection with no session attached — Desktop's
        # catalogue channel — can serve it.
        host = self._session_backend_host
        if method == "artifacts/list" and isinstance(host, SessionBackendHostArtifacts):
            return DispatchResult(
                await host.list_artifacts(
                    validate_params(ArtifactsListParams, raw_params)
                )
            )
        if method == "artifacts/markViewed" and isinstance(
            host, SessionBackendHostArtifacts
        ):
            return DispatchResult(
                await host.mark_artifacts_viewed(
                    validate_params(ArtifactsMarkViewedParams, raw_params)
                )
            )
        if method == "artifacts/runAction" and isinstance(
            host, SessionBackendHostArtifacts
        ):
            return DispatchResult(
                await host.run_artifact_action(
                    validate_params(ArtifactsRunActionParams, raw_params)
                )
            )
        if method == "artifacts/sync" and isinstance(host, SessionBackendHostArtifacts):
            return DispatchResult(
                await host.sync_artifacts(
                    validate_params(ArtifactsSyncParams, raw_params)
                )
            )
        if method == "subscriptions/list" and isinstance(
            host, SessionBackendHostSubscriptions
        ):
            return DispatchResult(
                await host.list_subscriptions(
                    validate_params(SubscriptionsListParams, raw_params)
                )
            )
        if method == "subscriptions/set" and isinstance(
            host, SessionBackendHostSubscriptions
        ):
            return DispatchResult(
                await host.set_subscription(
                    validate_params(SubscriptionsSetParams, raw_params)
                )
            )
        if method in _ROUTED_SESSION_MUTATION_METHODS:
            return await self._dispatch_session_mutation(
                method,
                raw_params,
                route_held=route_held,
                publish_started_archives=publish_started_archives,
            )
        if method == "session/fork":
            params = validate_params(SessionForkParams, raw_params)
            await self._fork_source_settled(raw_params)
            if params.attach:
                self._require_replaceable_root()
            with self._replacing_root() if params.attach else nullcontext():
                result = await self._session_backend_host.fork(params)
                response = result.response
                if result.backend is not None:
                    snapshot = await self._activate_backend(
                        result.backend, params.history_limit
                    )
                    response = response.model_copy(
                        update={
                            "state": snapshot.state,
                            "last_event_id": snapshot.last_event_id,
                            "runtime_generation": snapshot.runtime_generation,
                        }
                    )
                    self._idle_release.opened(
                        viewing=False, idle_enabled=self._idle_release_enabled()
                    )
            return DispatchResult(
                response,
                after_response=result.after_response,
                session_attached=result.backend is not None,
            )
        if handoff := await self._dispatch_backend_host_handoff(method, raw_params):
            return handoff
        return await self._dispatch_backend_host_lifecycle(method, raw_params)

    async def _dispatch_session_mutation(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        route_held: bool,
        publish_started_archives: bool,
    ) -> DispatchResult | None:
        prepared = self._prepare_session_mutation(method, raw_params)
        if prepared is None:
            return None
        session_id, wire_params, response_type, run_local = prepared
        if route_held and (self._root is None or self._root.session_id != session_id):
            for attempt in range(2):
                routed = await self.route_held_request(session_id, method, wire_params)
                if routed is not None:
                    response = validate_wire(response_type, routed)
                    await self._on_routed_session_mutation(session_id, response)
                    return DispatchResult(response)
                try:
                    response = await run_local()
                except (SessionBackendError, RequestFailure) as exc:
                    if attempt == 0 and _is_session_busy_error(exc):
                        continue
                    raise
                if publish_started_archives:
                    await self._publish_started_archives(response)
                return DispatchResult(response)
        response = await run_local()
        if self._root is not None and self._root.session_id == session_id:
            await self._flush_backend_events(self._root)
        if publish_started_archives:
            await self._publish_started_archives(response)
        return DispatchResult(response)

    def _prepare_session_mutation(  # noqa: PLR0911 - explicit dispatch per mutation method
        self, method: str, raw_params: dict[str, Any]
    ) -> (
        tuple[
            str,
            dict[str, Any],
            type[ProtocolModel],
            Callable[[], Awaitable[ProtocolModel]],
        ]
        | None
    ):
        host = self._session_backend_host
        if method == "session/rename":
            params = validate_params(SessionTitleUpdateParams, raw_params)
            return (
                params.session_id,
                params.model_dump(mode="json", by_alias=True),
                SessionTitleUpdateResponse,
                lambda: host.rename(params),
            )
        if method == "session/move":
            if not isinstance(host, SessionBackendHostMove):
                return None
            move_params = validate_params(SessionMoveParams, raw_params)
            attached = self._attached_root(move_params.session_id)
            return (
                move_params.session_id,
                move_params.model_dump(mode="json", by_alias=True),
                SessionMoveResponse,
                lambda: host.move(move_params, attached),
            )
        if method == "session/relocate":
            if not isinstance(host, SessionBackendHostRelocate):
                return None
            relocate_params = validate_params(SessionRelocateParams, raw_params)
            attached = self._attached_root(relocate_params.session_id)
            return (
                relocate_params.session_id,
                relocate_params.model_dump(mode="json", by_alias=True),
                SessionRelocateResponse,
                lambda: host.relocate(relocate_params, attached),
            )
        if method == "session/pin":
            if not isinstance(host, SessionBackendHostPin):
                raise method_not_found(method)
            pin_params = validate_params(SessionPinParams, raw_params)
            return (
                pin_params.session_id,
                pin_params.model_dump(mode="json", by_alias=True),
                SessionPinResponse,
                lambda: host.pin(pin_params),
            )
        if method == "session/archive":
            if not isinstance(host, SessionBackendHostArchive):
                raise method_not_found(method)
            archive_params = validate_params(SessionArchiveParams, raw_params)

            async def run_archive() -> SessionArchiveResponse:
                response = await host.archive(archive_params)
                await asyncio.to_thread(touch_stale_marker)
                if (
                    self._session_states is not None
                    and (owner := self._activity_owner()) is not None
                ):
                    self._session_states.tell_all(
                        archive_params.session_id,
                        extra_owner=owner,
                        settled_changed=True,
                    )
                return response

            return (
                archive_params.session_id,
                archive_params.model_dump(mode="json", by_alias=True),
                SessionArchiveResponse,
                run_archive,
            )
        if method == "session/markAsSeen":
            if not isinstance(host, SessionBackendHostSeenState):
                raise method_not_found(method)
            seen_params = validate_params(SessionMarkAsSeenParams, raw_params)
            return (
                seen_params.session_id,
                seen_params.model_dump(mode="json", by_alias=True),
                EmptyResponse,
                lambda: host.mark_as_seen(seen_params),
            )
        if not isinstance(host, SessionBackendHostSeenState):
            raise method_not_found(method)
        unseen_params = validate_params(SessionMarkAsUnseenParams, raw_params)
        return (
            unseen_params.session_id,
            unseen_params.model_dump(mode="json", by_alias=True),
            EmptyResponse,
            lambda: host.mark_as_unseen(unseen_params),
        )

    async def _on_routed_session_mutation(
        self, session_id: str, response: ProtocolModel
    ) -> None:
        host = self._runtime.session_backend_host_if_ready()
        if isinstance(host, SessionBackendHostListingCache):
            host.invalidate_listings()
        if isinstance(response, SessionArchiveResponse):
            self.notify_scheduled_loops_changed(session_id)
        if self._open_sessions is not None:
            storage = await self._stored_change_root()
            await publish_stored_change(self._open_sessions, storage, session_id)
            await self._publish_started_archives(response, storage=storage)

    async def _publish_started_archives(
        self, response: ProtocolModel, *, storage: str | None = None
    ) -> None:
        if (
            self._open_sessions is not None
            and isinstance(response, SessionArchiveResponse)
            and response.started_sessions is not None
            and response.started_sessions.archived
        ):
            resolved = (
                storage if storage is not None else await self._stored_change_root()
            )
            for started_id in response.started_sessions.archived:
                await publish_stored_change(self._open_sessions, resolved, started_id)
                self.notify_scheduled_loops_changed(started_id)

    async def _with_stored_session_id(
        self, params: SessionResumeParams
    ) -> SessionResumeParams:
        """``params`` naming its Session by full ID, so a short ID passes the
        same checks and opens the same Session, on either runtime.
        """
        if params.session_id != shorten_session_id(params.session_id):
            return params
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostStorageRoot):
            return params
        # The store this resume opens from: a project's config may name its own.
        # A failure here is the resume's own, so it is not swallowed.
        root = await host.storage_root(params.agent_config)
        session_id = await asyncio.to_thread(
            stored_session_id, str(root), params.session_id
        )
        return params.model_copy(update={"session_id": session_id})

    async def _stored_change_root(self) -> str | None:
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostStorageRoot):
            return None
        try:
            return str(await host.storage_root())
        except Exception:
            return None

    def _compacting_root(self) -> SessionBackend | None:
        root = self._root
        if isinstance(root, SessionBackendCompactionWork) and root.compacting:
            return root
        return None

    async def _reattach_compacting_root(
        self, method: str, root: SessionBackend, params: SessionResumeParams
    ) -> SessionReadResponse:
        """Resume the root that is compacting, for the client that holds it."""
        if root.session_id != params.session_id:
            self._require_replaceable_root()
        if self._activity_owner() != self._root_owner:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT, "Session is held by another client"
            )
        if isinstance(root, SessionBackendClientWidening):
            await root.widen_for_client(params.agent_config)
        return await self._activate_lifecycle_backend(
            method, root, params.history_limit
        )

    def _require_replaceable_root(self) -> None:
        if self._compacting_root() is not None:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT, "Cannot replace a session during compaction"
            )

    @contextmanager
    def _replacing_root(self) -> Iterator[None]:
        """Refuse manual compaction until the replacement is adopted.

        Adopting it shuts the attached session down, which would cancel a
        compaction started meanwhile.
        """
        self._root_replacements += 1
        try:
            yield
        finally:
            self._root_replacements -= 1

    def _require_compactable_root(self) -> None:
        if self._root_replacements:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "Cannot compact a session while it is being replaced",
            )
        if self._deleting_attached_root():
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "Cannot compact a session while it is being deleted",
            )

    def _deleting_attached_root(self) -> bool:
        """Whether a delete still running, also after its request was
        cancelled, deletes the attached root. The delete shuts the root down,
        which would cancel a compaction started meanwhile.
        """
        root = self._root
        return root is not None and any(
            deleted is root for deleted in self._backend_deletes.values()
        )

    def _attached_root(self, session_id: str) -> SessionBackend | None:
        if self._root is not None and self._root.session_id == session_id:
            return self._root
        return None

    async def _read_stored_session_config(
        self, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        """A stored session's configuration, answered without resuming it.

        The attached session answers for itself: it is the one holding the
        configuration the next turn will run. Only a session this connection is
        not sitting on reaches the store.
        """
        params = validate_params(ConfigReadParams, raw_params)
        if params.session_id is None:
            return None
        if self._root is not None and self._root.session_id == params.session_id:
            return None
        if not isinstance(self._session_backend_host, SessionBackendHostConfigRead):
            return None
        return DispatchResult(await self._session_backend_host.read_config(params))

    async def _dispatch_backend_host_read(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method == "config/read":
            return await self._read_stored_session_config(raw_params)
        if method == "session/cut/read":
            validate_params(CutSessionsReadParams, raw_params)
            if self._cuts is None:
                return DispatchResult(CutSessionsReadResponse())
            config = (await self._host_handler.user_config_orchestrator()).config
            return DispatchResult(await self._cuts.read(config.session_logging))
        if method == "session/list":
            response = await self._session_backend_host.list(
                validate_params(SessionListParams, raw_params)
            )
            return DispatchResult(response)
        response = await self._session_backend_host.read(
            validate_params(SessionReadParams, raw_params)
        )
        return DispatchResult(response)

    async def _dispatch_backend_host_handoff(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        """Route the Host operations that hand the connection a new session.

        Both replace the attached backend rather than mutate it, so both run
        under a lifecycle transition and answer with the session re-attached.
        """
        if rewound := await self._dispatch_rewind_fork(method, raw_params):
            return rewound
        return await self._dispatch_history_clear(method, raw_params)

    async def _dispatch_history_clear(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method != "session/history/clear":
            return None
        if not isinstance(self._session_backend_host, SessionBackendHistoryClearHost):
            return None
        params = validate_params(SessionHistoryClearParams, raw_params)
        root = self._root
        if root is None:
            raise RequestFailure(ProtocolErrorCode.CONFLICT, _NO_SESSION_MESSAGE)
        async with self._lifecycle_transition():
            self._require_replaceable_root()
            with self._replacing_root():
                result = await self._session_backend_host.clear_history(root, params)
                try:
                    await self._activate_backend(result.backend, 200)
                except BaseException:
                    if result.on_failure is not None:
                        result.on_failure()
                    raise
            self._idle_release.reopened(idle_enabled=self._idle_release_enabled())
        return DispatchResult(
            SessionHistoryClearResponse(
                state=result.state, session_log=result.session_log
            ),
            after_response=result.after_response,
            session_attached=True,
            runtime_updated=True,
        )

    async def _dispatch_rewind_fork(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        """Route the fork half of ``session/rewind`` to the Host, if it owns it.

        Only the fork half: an in-place rewind never changes session identity,
        so it stays on the attached backend. A Host without this capability —
        or a request arriving before a session is attached — falls through to
        the backend's own ``session/rewind``.
        """
        if method != "session/rewind" or self._root is None:
            return None
        if not isinstance(self._session_backend_host, SessionBackendRewindForkHost):
            return None
        params = validate_params(SessionRewindParams, raw_params)
        if params.inplace:
            return None
        async with self._lifecycle_transition():
            root = self._require_root()
            self._require_replaceable_root()
            with self._replacing_root():
                result = await self._session_backend_host.rewind_fork(root, params)
                await self._activate_backend(result.backend, 200)
            self._idle_release.reopened(idle_enabled=self._idle_release_enabled())
        return DispatchResult(
            result.response,
            after_response=result.after_response,
            session_attached=True,
            runtime_updated=True,
        )

    async def _dispatch_backend_host_lifecycle(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method not in _SESSION_BACKEND_HOST_LIFECYCLE_METHODS:
            return None
        async with self._lifecycle_transition():
            if self._credential_selection is not None:
                await self._credential_selection.prepare_session_open()
            # A resume reattaching the compacting root replaces nothing, but
            # that compaction refuses another one anyway.
            with self._replacing_root():
                result = await self._dispatch_backend_host_lifecycle_locked(
                    method, raw_params
                )
                if self._cuts is not None and method == "session/continue":
                    await self._cuts.recovered(self._root)
                return result

    async def _dispatch_backend_host_lifecycle_locked(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        if method != "session/resume":
            self._require_replaceable_root()
        if method == "session/start":
            async with scratch_folder_for(
                validate_params(SessionStartParams, raw_params)
            ) as params:
                lifecycle = await self._session_backend_host.start(params)
                try:
                    first_turn = await self._apply_start_choices(
                        lifecycle.backend, params
                    )
                except BaseException:
                    await self._discard_started(lifecycle.backend)
                    raise
            self._record_session_created(lifecycle.backend)
            response = await self._activate_lifecycle_backend(
                method, lifecycle.backend, params.history_limit
            )
            self._idle_release.opened(
                viewing=False, idle_enabled=self._idle_release_enabled()
            )
            return DispatchResult(
                SessionStartResponse(
                    state=response.state,
                    last_event_id=response.last_event_id,
                    runtime_generation=response.runtime_generation,
                ),
                after_response=_in_order(
                    lifecycle.after_response,
                    first_turn.after_response if first_turn else None,
                ),
                on_response_abandoned=(
                    first_turn.on_response_abandoned if first_turn else None
                ),
                session_attached=True,
            )
        if method == "session/resume":
            params = await self._with_stored_session_id(
                validate_params(SessionResumeParams, raw_params)
            )
            after_response = None
            # The owner belongs to the live backend, not to notification delivery:
            # a transport can disappear halfway through a resume.
            root = self._compacting_root()
            if root is None:
                response = await self._attach_parked(params)
                attached_parked = response is not None
            else:
                response = await self._reattach_compacting_root(method, root, params)
                attached_parked = False
            if response is None:
                async with self._opening(params.session_id):
                    host = self._session_backend_host
                    if self._left_turn_session == params.session_id and isinstance(
                        host, SessionBackendHostSavedOpenOptions
                    ):
                        lifecycle = await host.resume_with_saved_open_options(params)
                    else:
                        lifecycle = await host.resume(params)
                    after_response = lifecycle.after_response
                    response = await self._activate_lifecycle_backend(
                        method, lifecycle.backend, params.history_limit
                    )
            # A viewing resume can still carry on the saved turn. The
            # runtime, not the viewing hint, tells us whether it did.
            if self._cuts is not None:
                await self._cuts.recovered(self._root, taken_back=attached_parked)
            self._idle_release.opened(
                viewing=params.viewing, idle_enabled=self._idle_release_enabled()
            )
            return DispatchResult(
                SessionResumeResponse(
                    state=response.state,
                    last_event_id=response.last_event_id,
                    runtime_generation=response.runtime_generation,
                ),
                after_response=after_response,
                session_attached=True,
                runtime_updated=True,
                callbacks_checked=attached_parked,
            )
        if method == "session/continue":
            params = validate_params(SessionContinueParams, raw_params)
            host = self._session_backend_host
            gated = isinstance(host, SessionBackendHostGatedContinue)
            if self._enforces_ownership() and not gated:
                # It could open a session another connection holds.
                raise RequestFailure(
                    ProtocolErrorCode.NOT_IMPLEMENTED,
                    "session/continue is not available on the shared app server "
                    "with this session backend",
                )
            async with AsyncExitStack() as claimed:
                if self._enforces_ownership() and gated:
                    # The session it picks is opened as a resume opens its
                    # own, and stays claimed until this channel holds it.
                    lifecycle = await host.continue_latest_opening(
                        params, functools.partial(self._claim_opening, claimed)
                    )
                else:
                    lifecycle = await host.continue_latest(params)
                response = await self._activate_lifecycle_backend(
                    method, lifecycle.backend, params.history_limit
                )
            self._idle_release.opened(
                viewing=False, idle_enabled=self._idle_release_enabled()
            )
            return DispatchResult(
                SessionContinueResponse(
                    state=response.state,
                    last_event_id=response.last_event_id,
                    runtime_generation=response.runtime_generation,
                ),
                after_response=lifecycle.after_response,
                session_attached=True,
                runtime_updated=True,
            )
        raise RuntimeError(f"Unsupported session lifecycle method: {method}")

    async def _discard_started(self, backend: SessionBackend) -> None:
        """A first turn that failed may already have saved the session, and the
        client never gets its id to delete it.
        """
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostDelete):
            await backend.shutdown()
            return
        await host.delete(SessionDeleteParams(session_id=backend.session_id))

    async def _apply_start_choices(
        self, backend: SessionBackend, params: SessionStartParams
    ) -> SessionBackendResult[TurnStartResponse] | None:
        """Everything but the first turn applies while the session is unsaved, so
        a rejected choice leaves no session behind. The model goes last: unless
        `session_only`, it also writes the user's default, which a choice
        rejected after it would leave changed. The host already applied and
        pinned `agent_config.agent`.
        """
        session_id = backend.session_id
        if params.title is not None:
            await self._session_backend_host.rename(
                SessionTitleUpdateParams(session_id=session_id, title=params.title)
            )
        if params.model is not None or params.reasoning_effort is not None:
            written = await backend.write_model_config(
                ModelConfigWriteParams(
                    session_id=session_id,
                    model_alias=params.model,
                    reasoning_effort=params.reasoning_effort,
                    session_only=params.session_only,
                )
            )
            if written.response.rejected or written.response.failures:
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS,
                    "; ".join(written.response.failures)
                    or "The configuration rejected the model choice",
                )
        if params.first_turn is None:
            return None
        return await backend.start_turn(
            TurnStartParams(
                session_id=session_id,
                message=params.first_turn.message,
                client_user_message_id=params.first_turn.client_user_message_id,
            )
        )

    def _record_session_created(self, backend: SessionBackend) -> None:
        logger.debug(
            "Session created: harness=%s session_id=%s",
            self._session_backend_host.harness_kind,
            backend.session_id,
        )

    async def _dispatch_backend_operation(
        self, root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method.startswith("session/turn/"):
            return await self._dispatch_backend_turn(root, method, raw_params)
        match method.partition("/")[0]:
            case "session":
                return await self._dispatch_backend_session(root, method, raw_params)
            case "turn":
                return await self._dispatch_backend_turn(root, method, raw_params)
            case "config":
                return await self._dispatch_backend_config(root, method, raw_params)
            case "callback":
                return await self._dispatch_backend_callback(root, method, raw_params)
        return None

    @staticmethod
    async def _dispatch_backend_session(
        root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method == "session/agent/update":
            result = await root.switch_agent(
                validate_params(AgentSwitchParams, raw_params)
            )
            return DispatchResult(
                result.response,
                after_response=result.after_response,
                runtime_updated=result.response.applied,
            )
        if method == "session/approvalPolicy/update":
            result = await root.switch_approval_policy(
                validate_params(ApprovalPolicySwitchParams, raw_params)
            )
            return DispatchResult(
                result.response,
                after_response=result.after_response,
                runtime_updated=result.response.applied,
            )
        if method == "session/settings/update":
            result = await root.update_settings(
                validate_params(SessionSettingsUpdateParams, raw_params)
            )
            return DispatchResult(result.response, after_response=result.after_response)
        if method == "session/context/inject":
            result = await root.inject_context(
                validate_params(ContextInjectParams, raw_params)
            )
            return DispatchResult(result.response, after_response=result.after_response)
        if method == "session/compact":
            result = await root.compact(
                validate_params(SessionCompactParams, raw_params)
            )
            return DispatchResult(
                result.response,
                events_flushed=result.events_flushed,
                after_response=result.after_response,
                on_response_abandoned=result.on_response_abandoned,
            )
        return None

    async def _dispatch_backend_turn(
        self, root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method == "session/turn/enqueue":
            result = await root.enqueue_turn(
                validate_params(TurnEnqueueParams, raw_params)
            )
        elif method == "session/turn/queue/read":
            result = await root.read_turn_queue(
                validate_params(TurnQueueReadParams, raw_params)
            )
        elif method == "session/turn/queue/remove":
            result = await root.remove_queued_turn(
                validate_params(TurnQueueRemoveParams, raw_params)
            )
        elif method == "session/turn/queue/replace":
            result = await root.replace_queued_turn(
                validate_params(TurnQueueReplaceParams, raw_params)
            )
        elif method in {
            "session/turn/queue/edit/start",
            "session/turn/queue/edit/save",
            "session/turn/queue/edit/cancel",
            "session/turn/queue/edit/abandon",
        }:
            result = await AppServer._dispatch_backend_queued_edit(
                root, method, raw_params
            )
        elif method == "session/turn/queue/steer":
            if not isinstance(root, SessionBackendQueuedTurnSteering):
                raise RequestFailure(
                    ProtocolErrorCode.NOT_IMPLEMENTED,
                    "The selected session backend does not support queued steering",
                )
            result = await root.steer_queued_turn(
                validate_params(TurnQueueSteerParams, raw_params)
            )
        elif method == "session/turn/queue/resume":
            result = await root.resume_turn_queue(
                validate_params(TurnQueueResumeParams, raw_params)
            )
        elif method == "turn/start":
            params = validate_params(TurnStartParams, raw_params)
            AppServer._check_expected_runtime_generation(
                root, params.session_id, params.expected_runtime_generation
            )
            result = await root.start_turn(params)
        elif method == "turn/steer":
            params = validate_params(TurnSteerParams, raw_params)
            AppServer._check_expected_runtime_generation(
                root, params.session_id, params.expected_runtime_generation
            )
            result = await root.steer_turn(params)
        elif method == "turn/retry":
            result = await root.retry_turn(validate_params(TurnRetryParams, raw_params))
        elif method == "turn/interrupt":
            params = validate_params(TurnInterruptParams, raw_params)
            result = await root.interrupt_turn(params)
            if self._cuts is not None and params.session_id == root.session_id:
                await self._cuts.remove(root)
        else:
            return None
        return DispatchResult(
            result.response,
            after_response=result.after_response,
            on_response_abandoned=result.on_response_abandoned,
            runtime_updated=result.runtime_updated,
        )

    @staticmethod
    def _check_expected_runtime_generation(
        root: SessionBackend, session_id: str, expected_runtime_generation: str | None
    ) -> None:
        if expected_runtime_generation is None or session_id != root.session_id:
            return
        active_generation = (
            root.runtime_generation
            if isinstance(root, SessionBackendRuntimeGeneration)
            else None
        )
        if active_generation == expected_runtime_generation:
            return
        raise RequestFailure(
            ProtocolErrorCode.STALE_RUNTIME_GENERATION,
            runtime_generation_mismatch_message(
                session_id, expected_runtime_generation, active_generation
            ),
            runtime_generation_mismatch_data(
                session_id, expected_runtime_generation, active_generation
            ),
        )

    @staticmethod
    async def _dispatch_backend_queued_edit(
        root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> SessionBackendResult[Any]:
        if not isinstance(root, SessionBackendQueuedTurnEditing):
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                "The selected session backend does not support queued editing",
            )
        if method == "session/turn/queue/edit/start":
            return await root.start_queued_turn_edit(
                validate_params(TurnQueueEditStartParams, raw_params)
            )
        if method == "session/turn/queue/edit/save":
            return await root.save_queued_turn_edit(
                validate_params(TurnQueueEditSaveParams, raw_params)
            )
        if method == "session/turn/queue/edit/abandon":
            return await root.abandon_queued_turn_edit(
                validate_params(TurnQueueEditAbandonParams, raw_params)
            )
        return await root.cancel_queued_turn_edit(
            validate_params(TurnQueueEditCancelParams, raw_params)
        )

    async def _dispatch_backend_config(
        self, root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method == "config/write":
            result = await root.write_config(
                validate_params(ConfigWriteParams, raw_params)
            )
            runtime_updated = result.response.applied
        elif method == "config/model/write":
            result = await root.write_model_config(
                validate_params(ModelConfigWriteParams, raw_params)
            )
            runtime_updated = result.response.applied
        elif method == "config/reload":
            result = await root.reload_config(
                validate_params(ConfigReloadParams, raw_params)
            )
            runtime_updated = True
        else:
            return None
        return DispatchResult(
            result.response,
            after_response=result.after_response,
            runtime_updated=runtime_updated,
        )

    @staticmethod
    async def _dispatch_backend_callback(
        root: SessionBackend, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult | None:
        if method != "callback/result":
            return None
        result = await root.respond_to_callback(
            validate_params(CallbackResultParams, raw_params)
        )
        return DispatchResult(result.response, after_response=result.after_response)

    async def _open_initial_session(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        async with self._lifecycle_transition():
            root = self._root
            if root is None:
                return await self._open_initial_session_locked(method, raw_params)
        return await self._dispatch_to_root(method, raw_params)

    @asynccontextmanager
    async def _lifecycle_transition(self) -> AsyncIterator[None]:
        task = asyncio.current_task()
        if task is not None and task is self._lifecycle_lock_owner:
            yield
            return
        async with self._lifecycle_lock:
            self._lifecycle_lock_owner = task
            try:
                yield
            finally:
                self._lifecycle_lock_owner = None

    async def _open_initial_session_locked(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        result = await self._dispatch_backend_host_operation(method, raw_params)
        if result is not None:
            return result
        if method == "turn/start":
            start_params = validate_params(TurnStartParams, raw_params)
            if start_params.expected_runtime_generation is not None:
                raise RequestFailure(
                    ProtocolErrorCode.STALE_RUNTIME_GENERATION,
                    runtime_generation_mismatch_message(
                        start_params.session_id,
                        start_params.expected_runtime_generation,
                        None,
                    ),
                    runtime_generation_mismatch_data(
                        start_params.session_id,
                        start_params.expected_runtime_generation,
                        None,
                    ),
                )
        elif method == "turn/steer":
            steer_params = validate_params(TurnSteerParams, raw_params)
            if steer_params.expected_runtime_generation is not None:
                raise RequestFailure(
                    ProtocolErrorCode.STALE_RUNTIME_GENERATION,
                    runtime_generation_mismatch_message(
                        steer_params.session_id,
                        steer_params.expected_runtime_generation,
                        None,
                    ),
                    runtime_generation_mismatch_data(
                        steer_params.session_id,
                        steer_params.expected_runtime_generation,
                        None,
                    ),
                )
        raise RequestFailure(ProtocolErrorCode.CONFLICT, _NO_SESSION_MESSAGE)

    def _apply_initialize_registrations(
        self,
        plugins: list[AgentPlugin],
        definitions: list[ClientToolDefinitionParams],
        hook_definitions: list[ClientHookDefinitionParams],
    ) -> None:
        applied_client_hooks = False
        if self._configure_client_hooks is not None:
            try:
                self._configure_client_hooks(
                    hook_definitions, _ConnectionClientHookRunner(self._link)
                )
                applied_client_hooks = bool(hook_definitions)
            except ValueError as exc:
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS, str(exc)
                ) from exc
        if self._configure_agent_plugins is not None:
            try:
                self._configure_agent_plugins(
                    plugins, definitions, _ConnectionClientToolRunner(self._link)
                )
            except ValueError as exc:
                if applied_client_hooks and self._configure_client_hooks is not None:
                    self._configure_client_hooks(
                        [], _ConnectionClientHookRunner(self._link)
                    )
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS, str(exc)
                ) from exc

    async def _initialize(self, raw_params: dict[str, Any]) -> InitializeResponse:
        if self._initialization is not InitializationState.UNINITIALIZED:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_REQUEST, "initialize may only be called once"
            )
        params = validate_params(InitializeParams, raw_params)
        plugins = params.capabilities.agent_plugins
        definitions = params.capabilities.client_tool_definitions
        hook_definitions = params.capabilities.client_hook_definitions
        if (
            plugins or definitions
        ) and "tools/call" not in params.capabilities.client_tools:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS, "Client plugins require tools/call"
            )
        if hook_definitions and "hooks/invoke" not in params.capabilities.client_hooks:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS, "Client hooks require hooks/invoke"
            )
        if hook_definitions and self._open_sessions is not None:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "Client hooks require a dedicated client session host",
            )
        if (plugins or definitions) and self._configure_agent_plugins is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED, "Client tools are unavailable"
            )
        if hook_definitions and self._configure_client_hooks is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED, "Client hooks are unavailable"
            )
        if hook_definitions and self._root is not None:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "Client hooks cannot change while sessions are active",
            )
        if hook_definitions:
            try:
                validate_client_hook_definitions(hook_definitions)
            except ValueError as exc:
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS, str(exc)
                ) from exc
        # Before any connection state: a folder that does not resolve leaves
        # the connection as it was, so ``initialize`` can be sent again.
        environment = (
            None
            if params.environment is None
            else await _client_environment(
                params.environment.vars, params.environment.cwd
            )
        )
        self._apply_initialize_registrations(plugins, definitions, hook_definitions)
        self._client_info = params.client_info
        self._client_account = params.account
        self._client_instance = params.client_instance
        self._environment = environment
        self._client_capabilities = params.capabilities
        self._listen_to_session_states()
        if (capability := params.capabilities.platform_credentials) is not None:
            self._platform_credentials = ConnectionPlatformCredentialProvider(
                self._resolve_platform_credentials,
                kind=capability.kind,
                audience=capability.audience,
                tenants=self._oidc_tenants,
                declared_aliases=aliases_from_declaration(
                    params.capabilities.platform_credentials_registration
                ),
            )
        # The mechanism a CLI connection binds reads its environment: an
        # explicit key there is this client's, not the process's. It is bound
        # for the connection's lifetime, so on what the keyring holds.
        with using_session_environment(self._environment):
            connection = self._start_lending(params.account)
            await await_cli_mechanism_reads(
                self._client_info, has_connection_credentials=connection is not None
            )
            self._credential_selection = ConnectionCredentialSelection(
                client=self._client_info,
                connection=connection,
                tenants=self._oidc_tenants,
            )
        self._initialization = InitializationState.INITIALIZE_RECEIVED
        if self._startup_timing is not None:
            self._startup_timing.initialized()
        return InitializeResponse(
            server_info=ServerInfo(name="vibe-app-server", version=__version__),
            protocol_version=APP_SERVER_PROTOCOL_VERSION,
            process_id=os.getpid(),
            platform_credentials=self._platform_credentials is not None,
            cli_auth_mechanism=self._credential_selection.cli_mechanism,
            # VIBE-7011: cmd.exe still gets quoted arguments escaped by the spawn.
            shell_command_syntax="posix" if uses_posix_shell() else "cmd",
            registered_client_hooks=(
                [hook.id for hook in hook_definitions] if hook_definitions else None
            ),
        )

    @property
    def connection_environment(self) -> SessionEnvironment | None:
        """The environment the client sent at initialize, if any."""
        return self._environment

    def _desktop_mcp_client_info(self) -> MCPClientInfo | None:
        hello = self._initialized_client_info()
        return desktop_mcp_client_info(
            hello.entrypoint, name=hello.name, version=hello.version
        )

    def _initialized_client_info(self) -> ClientInfo:
        if self._client_info is None:
            raise RuntimeError("App-server client metadata is unavailable")
        return self._client_info

    def _idle_release_enabled(self) -> bool:
        return (
            self._client_capabilities.idle_session_release
            and self._left_turn_session is None
        )

    def _view(self, raw_params: dict[str, Any]) -> DispatchResult:
        params = validate_params(SessionViewParams, raw_params)
        root = self._root
        if root is not None and root.session_id == params.session_id:
            self._idle_release.viewing(params.viewing)
        else:
            logger.debug("Ignored the view of %s, not open here", params.session_id)
        return DispatchResult(EmptyResponse())

    def notify_scheduled_loops_changed(
        self, session_id: str, *, defer_until: float | None = None
    ) -> None:
        owner = self._owner_key()
        if owner is not None and self._scheduled_loops is not None:
            self._scheduled_loops.notify_session_changed(
                owner, session_id, defer_until=defer_until
            )

    async def wake_due_scheduled_loop(self) -> LoopWakeResult:
        if self._request_tasks:
            await asyncio.gather(*tuple(self._request_tasks), return_exceptions=True)
        root = self._root
        if root is None:
            return LoopWakeResult(outcome="idle")
        ended_left_turn = (
            isinstance(root, SessionBackendLeftTurnEnd) and root.ended_left_turn
        )
        runs_loop = (
            isinstance(root, SessionBackendScheduledWork) and root.runs_loop_turn
        )
        if (
            isinstance(root, SessionBackendTurnWork)
            and root.has_turn_work
            and not runs_loop
        ):
            return LoopWakeResult(outcome="carried_on_turn")
        fired = (
            await root.fire_due_scheduled_loop()
            if isinstance(root, SessionBackendLoopScheduling)
            else False
        )
        if ended_left_turn:
            return LoopWakeResult(outcome="ended_turn")
        return LoopWakeResult(outcome="fired" if fired else "idle")

    async def _idle_for_release(self) -> bool:
        root = self._root
        if (
            root is None
            or self._closed
            or self._callback_deliveries.requests
            or self._backend_deletes
        ):
            return False
        loop_handoff = (
            await self._loop_handoff.check()
            if isinstance(root, SessionBackendScheduledWork)
            and root.has_scheduled_loops
            else False
        )
        if has_backend_work(root, loop_handoff_available=loop_handoff):
            return False
        if any(not task.done() for task in self._request_tasks):
            return False
        read = await root.read(
            SessionReadParams(
                session_id=root.session_id, history=None, turns=PageRequest(limit=1)
            )
        )
        return root is self._root and is_unused(
            root, read.state, loop_handoff_available=loop_handoff
        )

    async def _read_resident_cap(self) -> int:
        orchestrator = await self._host_handler.user_config_orchestrator()
        return orchestrator.config.max_resident_sessions

    async def _release_idle_session(self, reason: ReleaseReason) -> None:
        root = self._root
        if root is None or self._closed:
            return
        await self._send_notification(
            "session/released",
            SessionReleasedParams(
                session_id=root.session_id,
                reason=reason,
                last_request_id=self._last_request_id,
            ),
        )

    def _handle_notification(self, notification: Notification) -> None:
        with self._api_key_policy():
            if (
                notification.method == "initialized"
                and self._initialization is InitializationState.INITIALIZE_RECEIVED
            ):
                self._initialization = InitializationState.INITIALIZED
                self._note_self_hosted_deployment()
                self._gate_crash_reporting(self._host_handler.crash_reports_allowed)
                self._resume_left_turns()
                if self._on_initialized is not None:
                    self._on_initialized()
                return
            if (
                notification.method == "platformCredentials/invalidated"
                and self._initialization is InitializationState.INITIALIZED
                and self._platform_credentials is not None
            ):
                validate_wire(PlatformCredentialsInvalidatedParams, notification.params)
                principals = self._platform_credential_lenders.principals_for_lender(
                    self._platform_credentials
                )
                if (own := self._platform_credentials.cached_principal()) is not None:
                    principals.add(own)
                self._platform_credentials.invalidate()
                self._platform_credential_lenders.reinstate(self._platform_credentials)
                if self._invalidate_account is not None:
                    if principals:
                        for principal in principals:
                            self._invalidate_account(principal)
                    elif (
                        self._client_account is None
                        and not self._platform_credential_lenders.has_lenders()
                    ):
                        self._invalidate_account(None)
                self._refresh_experiments()
                return
        raise JsonRpcProtocolError(
            f"Unknown or unexpected client notification: {notification.method}"
        )

    async def _handle_response(  # noqa: PLR0911 - explicit pending-request routing
        self, response: JsonRpcErrorResponse | JsonRpcSuccessResponse
    ) -> None:
        request_id = response.id
        if not isinstance(request_id, int):
            raise JsonRpcProtocolError("Server request responses require integer IDs")
        platform_credentials = self._platform_credential_requests.pop(request_id, None)
        if platform_credentials is not None:
            _settle_platform_credentials(platform_credentials, response)
            return
        if request_id in self._abandoned_platform_credential_requests:
            self._abandoned_platform_credential_requests.discard(request_id)
            return
        pending = self._client_requests.pop(request_id, None)
        if pending is not None:
            if not pending.answer.done():
                pending.answer.set_result(response)
            return
        method = self._unanswered_client_requests.pop(request_id, None)
        if method is not None:
            logger.info(
                "%s %s answered after the tool gave up on it: %s",
                method,
                request_id,
                "refused" if isinstance(response, JsonRpcErrorResponse) else "answered",
            )
            return
        callback_route = self._callback_deliveries.requests.pop(request_id, None)
        if callback_route is None:
            raise JsonRpcProtocolError(
                f"Response does not match a pending server request: {request_id}"
            )
        session_id = callback_route.session_id
        callback_id = callback_route.callback_id
        if isinstance(response, JsonRpcErrorResponse):
            if callback_route.answered:
                return
            await self._reject_refused_callback(
                session_id, callback_id, response.error.message
            )
            return
        try:
            accepted = validate_callback_acknowledgement(
                callback_id, validate_wire(CallbackCallResponse, response.result)
            ).accepted
        except ValueError as exc:
            # A malformed acknowledgement refuses the delivery, not the connection.
            logger.warning(
                "Invalid acknowledgement of callback %s: %s", callback_id, exc
            )
            accepted = False
        if not accepted:
            if callback_route.answered:
                return
            await self._reject_refused_callback(
                session_id, callback_id, "Client did not accept callback delivery"
            )

    async def _notify(self, method: str, params: ProtocolModel) -> None:
        root = self._root
        # A session event the Host announces itself takes the next ID of the
        # session's own sequence, on its event stream.
        if (
            isinstance(params, EventNotificationParams)
            and isinstance(root, SessionBackendAnnouncements)
            and root.announce(method, params)
        ):
            return
        if (
            isinstance(
                params,
                ArtifactCreatedParams | ArtifactUpdatedParams | ArtifactDismissedParams,
            )
            and root is not None
            and params.session_id == root.session_id
        ):
            # Off the session's stream (while it attaches), an artifact goes
            # out unnumbered, as the artifact feed sends them: an ID of another
            # sequence would move a client's watermark.
            params = params.model_copy(update={"event_id": 0})
        else:
            params = self._sequence_notification(params)
        if isinstance(root, SessionBackendNotificationSink):
            if await root.publish_notification(method, params):
                return
        await self._route_notification(method, params)

    def _record_replay_event(
        self,
        method: str,
        params: ProtocolModel,
        *,
        child_session: bool = False,
        source_root: SessionBackend | None = None,
        source_root_id: str | None = None,
    ) -> None:
        if (
            self._closed
            or source_root is None
            or not isinstance(params, EventNotificationParams)
        ):
            return
        root = self._root
        if root is None or source_root is not root or source_root_id != root.session_id:
            return
        root_session_id = root.session_id if child_session else params.session_id
        self._event_replay.record(method, params, root_session_id=root_session_id)

    async def _route_notification(
        self,
        method: str,
        params: ProtocolModel,
        *,
        child_session: bool = False,
        source_root: SessionBackend | None = None,
        source_root_id: str | None = None,
    ) -> None:
        if (
            method in self._client_capabilities.disabled_notifications
            and not isinstance(params, EventNotificationParams)
        ):
            return
        if self._attaching:
            if (
                source_root is not None
                and self._replay_attached_root_id == source_root_id
            ):
                self._record_replay_event(
                    method,
                    params,
                    child_session=child_session,
                    source_root=source_root,
                    source_root_id=source_root_id,
                )
            self._pending_notifications.append(
                PendingNotification(
                    method,
                    params,
                    child_session=child_session,
                    source_root=source_root,
                    root_session_id=source_root_id,
                )
            )
            return
        sessionless_notification = (
            self._root is None
            and self._initialization is InitializationState.INITIALIZED
            and isinstance(
                params,
                MCPAuthUrlParams
                | ImportJobUpdatedParams
                | StorageUsageUpdatedParams
                | StorageLeftoversCleanProgressParams,
            )
        )
        if not self._connection_attached and not sessionless_notification:
            return
        self._record_replay_event(
            method,
            params,
            child_session=child_session,
            source_root=source_root,
            source_root_id=source_root_id,
        )
        await self._send_notification(method, params)

    async def _subscribe(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        """The connection's subscriptions to changes of stored sessions, and of
        the config a new session would run.
        """
        if method == "config/subscribe":
            validate_params(ConfigSubscribeParams, raw_params)
            self._subscribe_config_changes()
            return DispatchResult(EmptyResponse())
        if method == "session/states/subscribe":
            params = validate_params(SessionStatesSubscribeParams, raw_params)
            if params.enabled:
                self._start_session_states()
            else:
                self._stop_session_states_now()
            return DispatchResult(EmptyResponse())
        if method == "session/stored/subscribe":
            validate_params(StoredSessionSubscribeParams, raw_params)
            self._subscribe_stored_session_changes()
            return DispatchResult(EmptyResponse())
        host = self._session_backend_host
        if method == "session/lease/subscribe" and isinstance(
            host, SessionBackendHostLeaseWatch
        ):
            sessions = self._open_sessions
            return await self._leases.subscribe(
                host, sessions if self._enforces_ownership() else None, asker=self
            )
        if method == "artifacts/subscribe" and isinstance(
            host, SessionBackendHostArtifacts
        ):
            self._subscribe_artifacts()
            return DispatchResult(EmptyResponse())
        raise method_not_found(method)

    def _stop_storage_updates_now(self) -> None:
        stop = self._stop_storage_updates
        self._stop_storage_updates = None
        if stop is not None:
            stop()
        if self._storage_usage is not None:
            self._storage_usage.cancel_owner_cleans(self)

    async def _dispatch_storage_usage(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        service = self._storage_usage
        if service is None:
            raise method_not_found(method)
        if self._stop_storage_updates is None:
            self._stop_storage_updates = service.listen(
                self._route_notification, self._storage_telemetry
            )
        if method == "storage/usage/read":
            validate_params(StorageUsageReadParams, raw_params)
            return DispatchResult(await service.read())
        if method == "storage/usage/refresh":
            params = validate_params(StorageUsageRefreshParams, raw_params)
            return DispatchResult(await service.refresh(params))
        if method == "storage/sessions/delete":
            delete = validate_params(StorageSessionsDeleteParams, raw_params)
            return DispatchResult(await self._delete_stored_sessions(delete))
        if method == "storage/leftovers/clean":
            clean = validate_params(StorageLeftoversCleanParams, raw_params)
            try:
                return DispatchResult(
                    await service.clean_leftovers(
                        clean, owner=self, notify=self._route_notification
                    )
                )
            except DuplicateCleanOperationError as exc:
                raise RequestFailure(ProtocolErrorCode.CONFLICT, str(exc)) from exc
        if method == "storage/leftovers/clean/cancel":
            cancel = validate_params(StorageLeftoversCleanCancelParams, raw_params)
            return DispatchResult(service.cancel_clean_leftovers(cancel, owner=self))
        raise method_not_found(method)

    async def _delete_stored_sessions(
        self, params: StorageSessionsDeleteParams
    ) -> StorageSessionsDeleteResponse:
        """A plain delete of the named sessions, archived or not, as
        ``session/delete`` does: each through it, one at a time, unless a live
        process holds its lease, read again right before that session's
        delete. Then their worktrees, by the same rule as ``session/delete``
        (``_worktree_deletion``), reported with what the last scan sized.
        """
        service = self._storage_usage
        if service is None:
            raise method_not_found("storage/sessions/delete")
        before = await service.read()
        histories = (
            {}
            if before.snapshot is None
            else {row.session_id: row.history_bytes for row in before.snapshot.sessions}
        )
        removed: list[str] = []
        kept: list[StorageSessionKept] = []
        for session_id in dict.fromkeys(params.session_ids):
            async with self._held_for_delete(session_id):
                kept_as = await self._delete_stored_session(service, session_id)
            if kept_as is None:
                removed.append(session_id)
            else:
                kept.append(StorageSessionKept(id=session_id, reason=kept_as))
        # Past this point the sessions are gone: whatever fails, the answer
        # must still list them, or clients would keep sessions with no files.
        if removed:
            for removed_id in removed:
                self._event_replay.discard_root(removed_id)
                self.notify_scheduled_loops_changed(removed_id)
            await asyncio.to_thread(touch_stale_marker)
        worktrees = await self._remove_deleted_worktrees(removed)
        freed = await service.finish_deletes(removed, worktrees)
        return StorageSessionsDeleteResponse(
            removed=removed,
            kept=kept,
            removed_worktree_ids=freed.removed_worktree_ids,
            kept_worktrees=freed.kept_worktrees,
            freed_bytes=sum(histories.get(item, 0) for item in removed)
            + freed.worktree_bytes,
            freed_bytes_at_least=freed.at_least,
        )

    async def _delete_stored_session(
        self, service: StorageUsageService, session_id: str
    ) -> StorageSessionKeptReason | None:
        """Why the session was kept, or None once deleted."""
        # Per session: one may have been opened while earlier ones went.
        if await asyncio.to_thread(service.open_session_ids, {session_id}):
            return "in_use"
        try:
            await self._delete_held_session(SessionDeleteParams(session_id=session_id))
        # The adapter refuses with SessionBackendError, the host handler
        # with RequestFailure; both carry a protocol code.
        except (RequestFailure, SessionBackendError) as exc:
            reason = _kept_reason(exc.code, exc.data)
            if reason == "error":
                logger.warning(
                    "Failed to delete stored session %s", session_id, exc_info=True
                )
            return reason
        # Broad: one failed delete must not keep the others from running.
        except Exception:
            logger.warning(
                "Failed to delete stored session %s", session_id, exc_info=True
            )
            return "error"
        return None

    async def _storage_telemetry(self) -> TelemetryClient:
        return await self._host_handler.setup_telemetry(self._initialized_client_info())

    def _subscribe_config_changes(self) -> None:
        if self._config_changes is None:
            raise method_not_found("config/subscribe")
        if self._unsubscribe_config is not None:
            return
        self._unsubscribe_config = self._config_changes.subscribe(
            lambda: self._send_notification_soon(
                "config/changed", ConfigChangedParams()
            )
        )

    def _listen_to_session_states(self) -> None:
        if not self._client_capabilities.session_states:
            return
        self._start_session_states()

    def _start_session_states(self) -> None:
        watch = self._session_states
        owner = self._activity_owner()
        if watch is None or owner is None or self._stop_session_states is not None:
            return

        def tell(settled_changed: bool) -> Callable[[str | None], None]:
            return lambda session_id: self._send_notification_soon(
                SESSION_STATES_CHANGED_METHOD,
                SessionStatesChangedParams(
                    session_id=session_id, settled_changed=settled_changed
                ),
            )

        stops = [
            watch.listen(owner, tell(False)),
            watch.listen(owner, tell(True), settled=True),
        ]

        def stop() -> None:
            for one in stops:
                one()

        self._stop_session_states = stop

    def _stop_session_states_now(self) -> None:
        stop = self._stop_session_states
        self._stop_session_states = None
        if stop is not None:
            stop()

    def _subscribe_stored_session_changes(self) -> None:
        if self._open_sessions is None:
            raise method_not_found("session/stored/subscribe")
        if self._unsubscribe_stored is not None:
            return
        self._unsubscribe_stored = self._open_sessions.stored_changes.subscribe(
            lambda session_id, earlier_ids: self._send_notification_soon(
                "session/stored/updated",
                StoredSessionUpdatedParams(
                    session_id=session_id, earlier_session_ids=list(earlier_ids)
                ),
            )
        )

    def _stop_process_subscriptions(self) -> None:
        unsubscribe = self._unsubscribe_config
        self._unsubscribe_config = None
        if unsubscribe is not None:
            unsubscribe()
        unsubscribe = self._unsubscribe_stored
        self._unsubscribe_stored = None
        if unsubscribe is not None:
            unsubscribe()

    def _stop_artifact_subscription(self) -> None:
        unsubscribe = self._unsubscribe_artifacts
        self._unsubscribe_artifacts = None
        if unsubscribe is not None:
            unsubscribe()

    def _account_left_turns(self) -> LeftTurns | None:
        """Only an account's left turns are listed and resumed."""
        return None if self._owner_key() is None else self._left_turns

    def _send_notification_soon(self, method: str, params: ProtocolModel) -> None:
        task = asyncio.create_task(self._send_notification(method, params))
        self._request_tasks.add(task)
        task.add_done_callback(self._request_tasks.discard)

    async def _send_notification(self, method: str, params: ProtocolModel) -> None:
        transport = self._transport
        if transport is None:
            return
        try:
            await transport.send({
                "jsonrpc": "2.0",
                "method": method,
                "params": params.model_dump(mode="json", by_alias=True),
            })
        except Exception:
            self._disconnect_current_client()

    async def _deliver_callback(self, callback: PublicCallbackEntry) -> None:
        transport = self._transport
        if transport is None or not self._connection_attached or self._attaching:
            return
        deliveries = self._callback_deliveries
        if callback.callback_id in deliveries.sent_since_attach:
            # The re-send after an attach and live delivery overlap, in either
            # order: the client already has it.
            return
        deliveries.sent_since_attach.add(callback.callback_id)
        if callback.detail.kind not in self._client_capabilities.callback_kinds:
            # The attach's check refuses such a client, unless it could not read
            # the callbacks or this one opened since: the client cannot answer
            # it, so it is rejected, as a refused delivery is.
            await self._reject_undeliverable_callback(callback)
            return
        request_id = self._next_request_id
        self._next_request_id += 1
        deliveries.requests[request_id] = CallbackDelivery(
            session_id=callback.session_id, callback_id=callback.callback_id
        )
        params = CallbackCallParams(callback=callback)
        try:
            await transport.send({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "callback/call",
                "params": params.model_dump(mode="json", by_alias=True),
            })
        except Exception:
            self._callback_deliveries.requests.pop(request_id, None)
            self._disconnect_current_client()

    async def _publish_callback(self, callback: PublicCallbackEntry) -> None:
        root = self._root
        if isinstance(root, SessionBackendCallbackSink):
            if await root.publish_callback(callback):
                return
        await self._deliver_callback(callback)

    def _mark_callback_answered(self, callback_id: str) -> None:
        for delivery in self._callback_deliveries.requests.values():
            if delivery.callback_id == callback_id:
                delivery.answered = True

    async def _activate_lifecycle_backend(
        self, method: str, backend: SessionBackend, history_limit: int
    ) -> SessionReadResponse:
        return await self._activate_backend(
            backend,
            history_limit,
            announce_running_turn=method in _RUNNING_TURN_ANNOUNCEMENT_METHODS,
        )

    async def _announce_running_turn(self) -> None:
        root = self._root
        if not isinstance(root, SessionBackendRunningTurnAnnouncement):
            return
        await root.announce_running_turn()
        await self._flush_backend_events(root)

    async def _wait_for_running_turn_announcement(self) -> None:
        """Let a reopened turn's `turn/started` reach the client before its callbacks.

        A client reads a `callback/call` against the turn it knows is running.
        """
        root = self._root
        if not isinstance(root, SessionBackendHeldEvents):
            return
        try:
            await asyncio.wait_for(
                root.wait_for_held_events(),
                timeout=_RUNNING_TURN_ANNOUNCEMENT_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "The resumed turn was not announced in time; sending its open "
                "callbacks anyway",
                extra={"session_id": root.session_id},
            )

    def _resend_open_callbacks_after_resync(self) -> None:
        """The client missed notifications while it was not reading. On
        ``connection/resync`` it reads its session again; its open callbacks
        are sent again, as when a client reattaches.
        """
        if self._closed or self._root is None or not self._connection_attached:
            return
        self._callback_deliveries.sent_since_attach.clear()

        async def resend() -> None:
            try:
                await self._redeliver_open_callbacks("connection/resync")
            except Exception:
                logger.warning("Could not send the open callbacks again", exc_info=True)

        task = asyncio.create_task(resend())
        self._request_tasks.add(task)
        task.add_done_callback(self._request_tasks.discard)

    async def _redeliver_open_callbacks(self, attach_method: str) -> None:
        callbacks = await self._read_open_callbacks(attach_method)
        # _deliver_callback skips one already sent live while the read was in
        # flight, and rejects one the client cannot answer.
        for callback in callbacks or []:
            await self._deliver_callback(callback)

    async def _reject_undeliverable_callback(
        self, callback: PublicCallbackEntry
    ) -> None:
        kind = callback.detail.kind
        logger.warning(
            "Rejecting callback %s: the client does not support %s",
            callback.callback_id,
            kind,
        )
        await self._reject_refused_callback(
            callback.session_id,
            callback.callback_id,
            f"The client does not support {kind} callbacks",
        )

    async def _reject_refused_callback(
        self, session_id: str, callback_id: str, message: str
    ) -> None:
        """Reject a callback the client cannot or will not answer.

        It may have closed meanwhile (answered, interrupted, its Turn ended):
        the client stays attached either way.
        """
        try:
            await self._reject_callback(session_id, callback_id, message)
        except Exception:
            logger.warning("Could not reject callback %s", callback_id, exc_info=True)

    async def _validate_open_callback_capabilities(
        self, attach_method: str, root: SessionBackend | None = None
    ) -> None:
        callbacks = (
            await self._read_open_callbacks(attach_method)
            if root is None
            else await self._read_callbacks_of(root, attach_method)
        )
        if callbacks is None:
            return
        required = {callback.detail.kind for callback in callbacks}
        missing = sorted(required - set(self._client_capabilities.callback_kinds))
        if not missing:
            return
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            f"Client does not support open callback kinds: {', '.join(missing)}",
            data=cast(JsonValue, {"missingCallbackKinds": missing}),
        )

    async def _read_open_callbacks(
        self, attach_method: str
    ) -> list[PublicCallbackEntry] | None:
        """The open callbacks an attach checks and sends, or None if unreadable.

        A failed read must not lock the client out of its Session: it still
        attaches and can answer, and callbacks that open later reach it live.
        """
        return await self._read_callbacks_of(self._root, attach_method)

    async def _read_callbacks_of(
        self, root: SessionBackend | None, attach_method: str
    ) -> list[PublicCallbackEntry] | None:
        if not isinstance(root, SessionBackendOpenCallbacks):
            return None
        try:
            callbacks = await root.read_open_callbacks()
        except Exception as exc:
            failure = _without_values(exc)
            logger.warning(
                "Could not read the open callbacks: %s", failure, exc_info=failure
            )
            self._report_dispatch_error(
                attach_method, failure, boundary="app_server_open_callbacks"
            )
            return None
        return [
            callback
            for callback in callbacks
            if isinstance(callback.state, OpenCallbackState)
        ]

    def client_info(self) -> ClientInfo:
        return self._initialized_client_info()

    def client_capabilities(self) -> ClientCapabilities:
        return self._client_capabilities

    def client_owner(self) -> JsonValue:
        """Who the connection is: its entrypoint and the account it reported.
        None when it reported no account: such a connection owns no turn.
        """
        account = self._client_account
        if account is None:
            return None
        return {
            "entrypoint": self._initialized_client_info().entrypoint,
            "account": account.model_dump(mode="json"),
        }

    def principal_scope(self) -> str:
        account = self._client_account
        if account is None:
            return ""
        org, workspace, user = account_key(account)
        return f"account:{org}:{workspace}:{user}"

    def left_turns_pending(self) -> Literal["listing"] | frozenset[str] | None:
        owner = self._owner_key()
        if owner is None or self._left_turns is None:
            return None
        return self._left_turns.pending_for_owner(owner)

    def lender_availability(self) -> LenderAvailability:
        """Whether a session of this connection's account can still borrow a
        sign-in once its own channel is gone. The account is kept after a
        close, so a parked session's link still answers.
        """
        return "none" if self._lending is None else self._lending.availability()

    def current_session_id(self) -> str:
        return self._require_root().session_id

    def account_gateway(self) -> AccountGateway | None:
        return self._account_gateway

    def identity_gateway(self) -> IdentityGateway | None:
        return self._identity_gateway

    async def _dispatch_local_mcp(
        self, method: str, raw_params: dict[str, Any]
    ) -> ProtocolModel:
        if self._local_mcp_tools is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_IMPLEMENTED,
                "Local MCP tools are not served by this app server",
            )
        return await self._local_mcp_tools.dispatch(method, raw_params)

    def _new_vibe_bot(self, sessions: VibeBotLocalSessions | None) -> VibeBotController:
        return VibeBotController(
            local_tools=self._new_vibe_bot_tools(),
            credentials=lambda: self.platform_credentials(MISTRAL_API_KEY_ENV),
            client=_VibeBotClientRequests(self),
            api_origin=lambda: self._host_handler.mistral_api_origin(),
            project_roots=_local_project_roots,
            client_instance=lambda: self._client_instance,
            session_artifacts=self._session_artifacts,
            session_state=self._live_session_callbacks,
            sessions=sessions
            or VibeBotLocalSessions(
                client_id_file=VIBE_HOME.path / VIBE_BOT_CLIENT_ID_FILE
            ),
        )

    async def _live_session_callbacks(
        self, session_id: str
    ) -> tuple[str | None, list[PublicCallbackEntry]] | None:
        """A session's starter and open callbacks, from its own live state:
        held by this channel or another of the process, or parked. None when
        none holds it (not loaded here yet). An id a `/clear` replaced has no
        starter and nothing open: nothing waits under it any more.
        """
        roots = list(self._live_roots())
        root = next((root for root in roots if root.session_id == session_id), None)
        if root is None:
            replaced = any(
                isinstance(other, SessionBackendOwnIds)
                and session_id in other.own_session_ids
                for other in roots
            )
            return (None, []) if replaced else None
        read = await root.read(
            SessionReadParams(session_id=session_id, history=None, turns=None)
        )
        return read.state.session.started_by_session_id, list(
            read.state.active_callbacks
        )

    def _live_roots(self) -> Iterator[SessionBackend]:
        """The sessions this process holds: this channel's, the other
        channels', and the parked ones.
        """
        if self._root is not None:
            yield self._root
        sessions = self._open_sessions
        if sessions is None:
            return
        for channel in sessions.channels():
            root = channel.held_root()
            if root is not None:
                yield root
        for parked in sessions.parked_sessions().values():
            root = parked.root()
            if root is not None:
                yield root

    async def _session_artifacts(self, session_id: str) -> list[PublicSessionArtifact]:
        host = self._session_backend_host
        if not isinstance(host, SessionBackendHostArtifacts):
            return []
        listed = await host.list_artifacts(ArtifactsListParams(session_id=session_id))
        return listed.artifacts

    def _new_vibe_bot_tools(self) -> LocalTools | None:
        """Read from the user's own config only: a repository's config could
        define a server under a name the user allowlisted.
        """
        if self._mcp_catalog_service is None:
            return None

        def catalogs() -> MCPCatalogService:
            service = self._mcp_catalog_service
            if service is None:
                raise RuntimeError("The connection has no MCP catalog")
            return service

        async def read_config() -> VibeConfigSchema:
            return (await self._host_handler.user_config_orchestrator()).config

        async def catalog(owner: object) -> ResolvedMCPCatalog:
            orchestrator = await self._host_handler.user_config_orchestrator()
            return await catalogs().resolve_catalog(orchestrator, owner=owner)

        async def mcp() -> LocalMCP:
            from mistralai_vibe_local_harness.vibe import MCPHTTPTransportPolicy

            identity = self._desktop_mcp_client_info()
            http_policy = (
                MCPHTTPTransportPolicy(
                    client_info=identity,
                    user_agent=mcp_user_agent(
                        "desktop", desktop_version=identity.version
                    ),
                )
                if identity is not None
                else None
            )
            return HarnessLocalMCP(
                catalog=catalog,
                authorization=catalogs().authentication,
                cache_root=VIBE_HOME.path / VIBE_BOT_MCP_CACHE_DIR,
                http_policy=http_policy,
            )

        return LocalTools(read_config=read_config, mcp=mcp)

    def _refresh_experiments(self) -> None:
        if self._refresh_open_experiments is not None:
            self._refresh_open_experiments()
            return
        if self._open_sessions is not None:
            self._open_sessions.refresh_experiments_for_auth_change()
        runtime = getattr(self, "_runtime", None)
        host = None if runtime is None else runtime.session_backend_host_if_ready()
        if isinstance(host, SessionBackendExperimentsRefresh):
            if self._open_sessions is None or not self._open_sessions.has_host(host):
                host.refresh_experiments_for_auth_change()
            return
        if self._root is not None and isinstance(
            self._root, SessionBackendExperimentsRefresh
        ):
            self._root.refresh_experiments_for_auth_change()

    def _select_connection_auth_mechanism(
        self, mechanism: AuthMechanism
    ) -> AuthMechanism | None:
        if self._credential_selection is not None:
            bound = self._credential_selection.select_mechanism(mechanism)
            if bound is not None:
                self._refresh_experiments()
            return bound
        return None

    async def _dispatch_setup_oidc(
        self, method: str, raw_params: dict[str, Any]
    ) -> ProtocolModel:
        select_params = (
            validate_params(OidcSelectTenantParams, raw_params)
            if method == "setup/oidc-select-tenant"
            else None
        )
        session_id = select_params.session_id if select_params is not None else None
        reservation: AbstractAsyncContextManager[None] = nullcontext()
        if select_params is not None and session_id is not None:
            validate_select_tenant_params(select_params)
            root = self._root
            if root is None:
                raise RequestFailure(ProtocolErrorCode.CONFLICT, _NO_SESSION_MESSAGE)
            if isinstance(root, SessionBackendOidcTenantSwitch):
                reservation = root.tenant_switch_reservation(session_id)
        async with reservation:
            return await self._execute_setup_oidc(
                method, raw_params, session_id=session_id
            )

    @functools.cached_property
    def _tenant_switch_rollbacks(self) -> set[asyncio.Task[None]]:
        return set()

    async def _rollback_in_session_tenant_switch(
        self,
        *,
        session_id: str,
        prior: Any,
        persisted_tenant: Any,
        generation: int,
        reload_runtime: bool,
    ) -> None:
        rolled_back = False
        try:
            with using_session_environment(self._environment):
                rolled_back = await self._setup_oidc.rollback_tenant_switch(
                    prior,
                    persisted_tenant=persisted_tenant,
                    expected_generation=generation,
                )
        except Exception:
            logger.warning(
                "Failed to roll back persisted OIDC tenant after switch error",
                exc_info=True,
            )
            return
        if not rolled_back or not reload_runtime:
            return
        root = self._root
        if root is None:
            return
        try:
            await root.reload_config(ConfigReloadParams(session_id=session_id))
        except Exception:
            logger.warning(
                "Failed to reload session config after OIDC tenant rollback",
                exc_info=True,
            )

    async def _execute_setup_oidc(
        self, method: str, raw_params: dict[str, Any], *, session_id: str | None
    ) -> ProtocolModel:
        invalidates_principals = method in {
            "setup/oidc-clear",
            "setup/oidc-select-tenant",
        }
        cleared_principals = (
            self._cli_oidc_principals_for_invalidation()
            if invalidates_principals
            else set()
        )
        persisted: list[tuple[Any, Any, int]] = []
        reload_started = False
        snapshot: OidcTenantResolver | None = None
        if invalidates_principals:
            snapshot = self._oidc_tenants.snapshot()
            self._pre_clear_oidc_tenants.append(snapshot)
        try:
            try:
                with using_session_environment(self._environment):
                    result = await self._setup_oidc.dispatch(
                        method,
                        raw_params,
                        client_info=self._initialized_client_info(),
                        environ=None
                        if self._environment is None
                        else self._environment.vars,
                        on_tenant_persisted=(
                            lambda tokens, tenant, gen: persisted.append((
                                tokens,
                                tenant,
                                gen,
                            ))
                        ),
                    )
            finally:
                if snapshot is not None:
                    self._pre_clear_oidc_tenants.remove(snapshot)
            if invalidates_principals and self._invalidate_account is not None:
                for principal in cleared_principals:
                    self._invalidate_account(principal)
            if session_id is not None and isinstance(result, OidcSelectTenantResponse):
                root = self._root
                if root is None:
                    raise RequestFailure(
                        ProtocolErrorCode.CONFLICT, _NO_SESSION_MESSAGE
                    )
                reload_started = True
                reload_result = await root.reload_config(
                    ConfigReloadParams(session_id=session_id)
                )
                runtime = (
                    root.runtime_updated_params().runtime
                    if isinstance(root, SessionBackendRuntimeView)
                    else reload_result.response.runtime
                )
                result = result.model_copy(update={"runtime": runtime})
        except OidcSignOutIncompleteFailure:
            if invalidates_principals:
                if self._invalidate_account is not None:
                    for principal in cleared_principals:
                        self._invalidate_account(principal)
                self._refresh_experiments()
            raise
        except BaseException:
            if session_id is not None and persisted:
                prior, persisted_tenant, generation = persisted[-1]
                rollback = asyncio.create_task(
                    self._rollback_in_session_tenant_switch(
                        session_id=session_id,
                        prior=prior,
                        persisted_tenant=persisted_tenant,
                        generation=generation,
                        reload_runtime=reload_started,
                    ),
                    name="vibe-oidc-tenant-rollback",
                )
                self._tenant_switch_rollbacks.add(rollback)
                rollback.add_done_callback(self._tenant_switch_rollbacks.discard)
                await asyncio.shield(rollback)
            raise
        if invalidates_principals:
            self._refresh_experiments()
        return result

    def _cli_oidc_principals_for_invalidation(self) -> set[str]:
        principals: set[str] = set()
        if self._credential_selection is not None:
            principals.update(
                self._credential_selection.known_cli_oidc_principals(
                    include_unbound=True
                )
            )
        principals.update(self._setup_oidc.replaced_principals(self._oidc_tenants))
        for snapshot in self._pre_clear_oidc_tenants:
            principals.update(self._setup_oidc.replaced_principals(snapshot))
        return principals

    def _on_cli_oidc_credentials_changed(self) -> None:
        principals = self._cli_oidc_principals_for_invalidation()
        if self._credential_selection is not None:
            self._credential_selection.invalidate_cli_oidc()
        else:
            self._oidc_tenants.invalidate()
        if self._invalidate_account is not None:
            for principal in principals:
                self._invalidate_account(principal)
        self._refresh_experiments()
        self._announce_credential_change()

    async def _credential_stored(
        self, result: SetupStoreCredentialResponse, *, api_key_selected: bool
    ) -> None:
        if result.outcome != "env_var_error":
            self._refresh_experiments()
            self._announce_credential_change()
        if not api_key_selected:
            return
        # Only cancel an in-flight OIDC attempt when a Mistral API-key write
        # actually succeeded and selected API_KEY; third-party keys, rejected
        # writes, and save errors leave any in-progress OIDC attempt
        # untouched. Re-persist API_KEY and re-bind the connection afterwards
        # in case the cancelled attempt had already entered its final
        # save/rebind.
        await self._setup_oidc.cancel_in_flight()
        self._select_connection_auth_mechanism(AuthMechanism.API_KEY)
        from vibe.setup.auth._auth_mechanism import write_persisted_auth_mechanism

        try:
            await asyncio.to_thread(
                write_persisted_auth_mechanism, AuthMechanism.API_KEY
            )
        except OSError:
            pass
        self._setup_oidc.flush_deferred_attempts()

    def _announce_credential_change(self) -> None:
        """A sign-in or sign-out on this connection changed the stored
        credential every connection of the process resolves: each one that
        follows the config (``config/subscribe``) re-reads it.
        """
        if self._config_changes is not None:
            self._config_changes.publish()

    def _on_api_key_migrated(self, old_principal: str | None) -> None:
        if self._invalidate_account is not None:
            self._invalidate_account(old_principal)

    async def _check_cli_login_supported(
        self, client_info: ClientInfo | None, environ: Mapping[str, str] | None
    ) -> str | None:
        from vibe.setup.auth._oidc_recovery import cli_login_unavailable_reason

        del client_info
        config: VibeConfigSchema | None
        if isinstance(self._root, SessionConnectorCatalogBinding):
            config = self._root.connector_config_orchestrator.config
        else:
            try:
                config = await self._host_handler.setup_config()
            except Exception:
                config = None
        return cli_login_unavailable_reason(config=config, environ=environ)

    async def _check_oidc_migration_eligibility(
        self, client_info: ClientInfo
    ) -> OidcMigrationEligibility:
        from vibe.setup.auth._oidc_migration import (
            OidcMigrationEligibility,
            is_vscode_migration_entrypoint,
        )

        env = None if self._environment is None else self._environment.vars
        if (
            client_info.entrypoint != "cli"
            and not is_vscode_migration_entrypoint(client_info.entrypoint, environ=env)
        ) or self._root is None:
            return OidcMigrationEligibility(eligible=False)
        if not isinstance(self._root, SessionBackendOidcMigration):
            return OidcMigrationEligibility(eligible=False)
        return await self._root.check_oidc_migration_eligibility()

    async def _fetch_oidc_customer_id(self) -> str | None:
        from vibe.core.config._defaults import DEFAULT_CONSOLE_BASE_URL
        from vibe.setup.auth._cli_oidc_platform_credentials import (
            CliOidcPlatformCredentialProvider,
        )
        from vibe.setup.auth.whoami import (
            AccountGatewayForbidden,
            AccountGatewayUnauthorized,
            AccountGatewayUnavailable,
            HttpAccountGateway,
        )

        console_base_url = DEFAULT_CONSOLE_BASE_URL
        if self._root is not None and isinstance(
            self._root, SessionBackendOidcMigration
        ):
            console_base_url = self._root.console_base_url()
        credentials = CliOidcPlatformCredentialProvider(self._oidc_tenants)
        gateway = self._account_gateway or HttpAccountGateway()
        try:
            whoami = await gateway.read(
                base_url=console_base_url, credentials=credentials, timeout=10.0
            )
        except (
            AccountGatewayForbidden,
            AccountGatewayUnauthorized,
            AccountGatewayUnavailable,
        ) as exc:
            logger.warning(
                "Could not verify OIDC account ownership after migration (%s)",
                type(exc).__name__,
            )
            return None
        customer_id = (whoami.customer_id or "").strip()
        return customer_id or None

    async def _dispatch_setup_logout(
        self, raw_params: dict[str, Any]
    ) -> DispatchResult:
        client_info = self._initialized_client_info()
        desktop_credentials = self._platform_credentials is not None
        is_cli_logout = not desktop_credentials and client_info.entrypoint != "desktop"
        cleared_principals = (
            self._cli_oidc_principals_for_invalidation() if is_cli_logout else set()
        )
        snapshot: OidcTenantResolver | None = None
        if is_cli_logout:
            snapshot = self._oidc_tenants.snapshot()
            self._pre_clear_oidc_tenants.append(snapshot)
        ran_sign_out = False
        try:
            result = await self._host_handler.logout(
                raw_params,
                client_info=client_info,
                clear_oidc=self._setup_oidc.clear_for_logout,
                desktop_credentials=desktop_credentials,
            )
            ran_sign_out = True
            return result
        except RequestFailure as exc:
            if exc.code not in {
                ProtocolErrorCode.INVALID_PARAMS,
                ProtocolErrorCode.INVALID_REQUEST,
            }:
                ran_sign_out = True
            raise
        finally:
            if snapshot is not None:
                self._pre_clear_oidc_tenants.remove(snapshot)
            if is_cli_logout and ran_sign_out:
                # Avoid probing the keyring again after sign-out already cleared
                # persisted credentials and auth_mechanism.json: compute the
                # post-logout default directly from explicit shell env + flag.
                from vibe.setup.auth._auth_mechanism import (
                    resolve_post_logout_auth_mechanism,
                )

                self.rebind_cli_credentials(
                    resolve_post_logout_auth_mechanism(
                        None if self._environment is None else self._environment.vars
                    )
                )
                if self._invalidate_account is not None:
                    for principal in cleared_principals:
                        self._invalidate_account(principal)
                self._refresh_experiments()
                # Sign-out removed the stored key every connection resolves;
                # an API-key-only logout never runs the OIDC clear that
                # announces it, and that one fires before the key goes.
                self._announce_credential_change()

    def rebind_cli_credentials(
        self, resolved: ResolvedAuthMechanism | None = None
    ) -> None:
        """Re-resolve CLI credentials in place for an in-process entry point."""
        if self._credential_selection is not None:
            with using_session_environment(self._environment):
                self._credential_selection.rebind_cli_mechanism(resolved)

    async def _connection_auth_telemetry(
        self, env_var: str, base_url: str | None = None
    ) -> AuthTelemetrySnapshot | None:
        selection = self._credential_selection
        if selection is None:
            return None
        with using_session_environment(self._environment):
            return await after_keyring_reads(
                lambda: selection.current_auth_telemetry(env_var, base_url)
            )

    async def _sign_out_cli_oidc(self, _env_var: str) -> bool:
        from vibe.setup.auth._oidc_config import OidcConfig, OidcError
        from vibe.setup.auth._oidc_credentials import (
            OidcSignOutIncompleteError,
            OidcStorageError,
        )

        invalid_config = False
        try:
            OidcConfig.from_env()
        except OidcError:
            invalid_config = True
        if not invalid_config:
            await self._dispatch_setup_oidc("setup/oidc-clear", {})
            return True
        cleared_principals = self._cli_oidc_principals_for_invalidation()
        snapshot = self._oidc_tenants.snapshot()
        self._pre_clear_oidc_tenants.append(snapshot)
        invalidate = False
        try:
            with using_session_environment(self._environment):
                cleared = await self._setup_oidc.clear_for_logout()
            invalidate = True
        except OidcSignOutIncompleteError as exc:
            invalidate = True
            raise OidcSignOutIncompleteFailure(
                ProtocolErrorCode.INTERNAL_ERROR, str(exc)
            ) from None
        except OidcStorageError as exc:
            raise RequestFailure(ProtocolErrorCode.INTERNAL_ERROR, str(exc)) from None
        finally:
            self._pre_clear_oidc_tenants.remove(snapshot)
            if invalidate:
                if self._invalidate_account is not None:
                    for principal in cleared_principals:
                        self._invalidate_account(principal)
                self._refresh_experiments()
        return cleared

    def _complete_api_key_sign_out(self) -> None:
        self._refresh_experiments()
        self._announce_credential_change()

    def _complete_oidc_sign_out(self, mechanism: AuthMechanism | None) -> None:
        from vibe.setup.auth._auth_mechanism import (
            AuthMechanismSource,
            ResolvedAuthMechanism,
            resolve_post_logout_auth_mechanism,
        )

        with using_session_environment(self._environment):
            resolved = (
                ResolvedAuthMechanism(
                    mechanism=mechanism, source=AuthMechanismSource.INFERRED
                )
                if mechanism is not None
                else resolve_post_logout_auth_mechanism(
                    None if self._environment is None else self._environment.vars
                )
            )
        self.rebind_cli_credentials(resolved)
        self._refresh_experiments()
        self._announce_credential_change()

    def platform_credentials(self, api_key_env_var: str) -> PlatformCredentialProvider:
        if self._credential_selection is not None:
            return self._credential_selection(api_key_env_var)
        # Before ``initialize``: no client yet, so nothing to keep.
        return select_platform_credentials(
            client=self._client_info,
            connection=self._platform_credentials,
            tenants=self._oidc_tenants,
            api_key_env_var=api_key_env_var,
        )

    def task_finished(self, task: asyncio.Task[None]) -> None:
        self._request_finished(task)

    async def notify(self, method: str, params: ProtocolModel) -> None:
        await self._notify(method, params)

    async def publish_callback(self, callback: PublicCallbackEntry) -> None:
        await self._publish_callback(callback)

    async def spawn_session(self, params: SessionSpawnParams) -> SessionSpawnResponse:
        if not self._client_capabilities.session_spawn:
            raise SessionSpawnError("The attached client cannot start sessions")
        host = self._session_spawn_host()
        if host is None:
            raise SessionSpawnError(
                "Vibe Desktop is not connected to this session right now, so it "
                "cannot start sessions. Do the task here, or tell the user to "
                "open this session and try again."
            )
        try:
            return await host._request_client(
                SESSION_SPAWN_METHOD,
                params,
                SessionSpawnResponse,
                sessionless=host is not self,
            )
        except _ClientUnreachable as exc:
            raise SessionSpawnError(
                f"Could not reach the client to start the session: {exc}"
            ) from exc
        except _ClientRequestLost as exc:
            raise SessionSpawnError(
                f"{exc} before confirming the session, so it may or may not have "
                "started. Do not start it again before the user has checked their "
                "sessions."
            ) from exc
        except _ClientRequestFailed as exc:
            raise SessionSpawnError(str(exc)) from exc

    def _session_spawn_host(self) -> AppServer | None:
        if self._serves_a_client() and self._connection_attached:
            return self
        owner = self._owner_key()
        sessions = self._open_sessions
        if owner is None or sessions is None:
            return None
        for channel in sessions.channels():
            if isinstance(channel, AppServer) and channel._spawns_sessions_for(owner):
                return channel
        logger.info("No client of this session's owner can start sessions here")
        return None

    def _spawns_sessions_for(self, owner: Owner) -> bool:
        return (
            not self._closed
            and self._serves_a_client()
            and self._initialization is InitializationState.INITIALIZED
            and self._client_capabilities.session_spawn_any_parent
            and self._owner_key() == owner
        )

    def _serves_a_client(self) -> bool:
        return self._transport is not None and self._left_turn_session is None

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        return await self._served_peers().list(params)

    async def read_peer_session(
        self, params: SessionPeerReadParams
    ) -> SessionPeerReadResponse:
        return await self._served_peers().read(params)

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        hosts = self._runtime.session_hosts
        if (host := hosts.of(params.target_session_id)) is not None:
            return await host.deliver(
                params
                if isinstance(params, HostedSendParams)
                else HostedSendParams.of(params),
                instance=self._client_instance,
            )
        return await self._served_peers().send(params, opening=opening)

    async def report_bot_approval(self, params: SessionBotApprovalParams) -> None:
        await self._vibe_bot.sessions.report_approval(
            params, instance=self._client_instance
        )

    async def tell_peer_session_waiting(self, params: SessionPeerWaitingParams) -> None:
        host = self._runtime.session_hosts.of(params.target_session_id)
        if host is not None:
            await host.deliver_waiting(params, instance=self._client_instance)
            return
        await self.send_to_peer_session(
            SessionPeerSendParams(
                target_session_id=params.target_session_id,
                text=waiting_text(params.waiting),
                idempotency_key=params.idempotency_key,
                sender=params.sender,
                hops=params.hops,
                # A message outside the turn it is owed: it owes nothing back.
                report=True,
            )
        )

    async def archive_peer_sessions(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse:
        return await self._served_peers().archive(params)

    async def restore_peer_sessions(
        self, params: SessionPeerRestoreParams
    ) -> SessionPeerRestoreResponse:
        return await self._served_peers().restore(params)

    async def rename_peer_session(
        self, params: SessionPeerRenameParams
    ) -> SessionPeerRenameResponse:
        return await self._served_peers().rename(params)

    async def mark_peer_sessions_seen(
        self, params: SessionPeerMarkSeenParams
    ) -> SessionPeerMarkSeenResponse:
        return await self._served_peers().mark_seen(params)

    async def pin_peer_sessions(
        self, params: SessionPeerPinParams
    ) -> SessionPeerPinResponse:
        return await self._served_peers().pin(params)

    def _served_peers(self) -> ServedSessionPeers:
        root = self._root
        if root is None:
            raise SessionPeerError("No session asks for other sessions here.")
        host = self._session_backend_host
        account = self._client_account
        return ServedSessionPeers(
            ChannelPeerRouting(
                caller_session_id=root.session_id,
                owner=None
                if account is None
                else LocalProjectCloudOwner(
                    organization_id=account.organization_id,
                    workspace_id=account.workspace_id,
                    user_id=account.user_id,
                ),
                list_sessions=host.list,
                held_by_caller=self.answer_held,
                stored_request=self._answer_stored,
                storage_root=host.storage_root
                if isinstance(host, SessionBackendHostStorageRoot)
                else None,
                open_sessions=self._open_sessions,
                open_request=self._own_channel_request(),
                process_peers=self._turns_in_flight_peers,
                caller_owner=self._activity_owner(),
                leave_message=host.leave_session_message
                if isinstance(host, SessionBackendHostMailbox)
                else None,
            )
        )

    async def _answer_stored(
        self, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """As a channel with no session answers it, from the store."""
        with store_read_caller(method):
            dispatched = await self._dispatch_backend_host_operation(
                method, params, route_held=False, publish_started_archives=False
            )
            if dispatched is None and method == "session/history/list":
                dispatched = await self._dispatch_stored_session(method, params)
        if dispatched is None:
            raise method_not_found(method)
        if dispatched.after_response is not None:
            dispatched.after_response()
        return dispatched.response.model_dump(mode="json", by_alias=True)

    async def route_held_request(
        self, session_id: str, method: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        host = self._session_backend_host

        async def lease_holder(target: str) -> tuple[bool, int | None]:
            if not isinstance(host, SessionBackendHostStorageRoot):
                return False, None
            return await held_lease_holder(await host.storage_root(), target)

        try:
            return await answer_held_session(
                session_id,
                method,
                params,
                open_sessions=self._open_sessions,
                process_peers=self._turns_in_flight_peers,
                lease_holder=lease_holder,
                owner=self._activity_owner(),
            )
        except PeerHeldElsewhere as exc:
            raise _session_busy(session_id, exc.process_id) from exc
        except PeerAnswerLost as exc:
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR,
                f"The app server holding session {session_id} did not answer",
                {"details": {"session_id": session_id, "process_id": exc.process_id}},
            ) from exc

    def _own_channel_request(
        self,
    ) -> Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None:
        """Opens a session on a channel of the process's own, initialized as
        this connection was, so the session runs as its client would run it.
        """
        request = self._request_on_own_channel
        client_info = self._client_info
        if request is None or client_info is None:
            return None
        initialize = InitializeParams(
            client_info=client_info,
            capabilities=self._client_capabilities.model_copy(
                update={"resume_left_turns": False, "session_spawn_any_parent": False}
            ),
            account=self._client_account,
        )

        async def open_request(
            session_id: str, method: str, params: dict[str, Any]
        ) -> dict[str, Any]:
            return await request(initialize, session_id, method, params)

        return open_request

    async def answer_held(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        owner: Owner | None = None,
    ) -> dict[str, Any] | None:
        """``method`` about the session this channel holds, answered as its
        client asking it would be, though no client may be attached; None when
        it holds another session or none.
        """
        root = self._root
        if self._closing_root or root is None or root.session_id != session_id:
            return None
        if owner is not None and self._activity_owner() != owner:
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT,
                "The session runs for another account than this connection's",
            )
        self._held_requests += 1
        self._held_requests_drained.clear()
        try:
            with store_read_caller(method):
                dispatched = await self._dispatch_to_root(
                    method, params, from_held=True
                )
            if dispatched.after_response is not None:
                dispatched.after_response()
            if dispatched.runtime_updated and isinstance(
                self._root, SessionBackendRuntimeView
            ):
                await self._notify(
                    "runtime/updated", self._root.runtime_updated_params()
                )
            return dispatched.response.model_dump(mode="json", by_alias=True)
        except SessionBackendError as exc:
            if exc.after_response is not None:
                exc.after_response()
            raise
        except RuntimeError:
            # Closed under the request: no longer held here.
            if self._root is root:
                raise
            return None
        finally:
            self._held_requests -= 1
            if self._held_requests == 0:
                self._held_requests_drained.set()

    async def _request_client[ResponseT: ProtocolModel](
        self,
        method: str,
        params: ProtocolModel,
        response_type: type[ResponseT],
        *,
        sessionless: bool = False,
    ) -> ResponseT:
        """A refusal or a malformed answer fails this request, not the
        connection. A ``sessionless`` request only needs an initialized
        client, not an attached session.
        """
        transport = self._transport
        if (
            transport is None
            or self._closed
            or (method == "hooks/invoke" and self._closing_client_hooks)
            or not (
                self._connection_attached
                or (
                    sessionless
                    and self._initialization is InitializationState.INITIALIZED
                )
            )
        ):
            raise _ClientRequestFailed("No client is attached")
        request_id = self._next_request_id
        self._next_request_id += 1
        pending = _ClientRequest(
            method=method, answer=asyncio.get_running_loop().create_future()
        )
        self._client_requests[request_id] = pending
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            # An option left out is absent rather than null.
            "params": params.model_dump(mode="json", by_alias=True, exclude_none=True),
        }
        try:
            if method == "hooks/invoke":
                await self._send_hook_request(transport, payload, pending.answer)
            else:
                try:
                    await transport.send(payload)
                except Exception as exc:
                    raise _ClientUnreachable(str(exc)) from exc
            response = await pending.answer
        finally:
            self._client_requests.pop(request_id, None)
            if pending.answer.cancelled() or not pending.answer.done():
                self._unanswered_client_requests[request_id] = method
        if isinstance(response, JsonRpcErrorResponse):
            raise _ClientRequestFailed(
                response.error.message, response.error.code, data=response.error.data
            )
        try:
            return validate_wire(response_type, response.result)
        except ValidationError as exc:
            detail = _summarize_validation_error(
                exc, allowed_fields=_schema_field_names(response_type)
            )
            raise _ClientRequestMalformed(
                f"The client answered {method} invalidly: {detail}"
            ) from exc

    async def _resolve_platform_credentials(
        self, params: PlatformCredentialsResolveParams
    ) -> PlatformCredentialsResolveResponse:
        transport = self._transport
        if transport is None or self._platform_credentials is None:
            raise RuntimeError("Desktop platform credentials are unavailable")
        request_id = self._next_request_id
        self._next_request_id += 1
        pending: asyncio.Future[PlatformCredentialsResolveResponse] = (
            asyncio.get_running_loop().create_future()
        )
        self._platform_credential_requests[request_id] = pending
        try:
            await transport.send({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "platformCredentials/resolve",
                "params": params.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
            })
            return await pending
        finally:
            self._platform_credential_requests.pop(request_id, None)
            if pending.cancelled() or not pending.done():
                self._abandoned_platform_credential_requests.add(request_id)

    def holding_owner(self) -> Owner | None:
        return None if self._closed else self._activity_owner()

    def held_root(self) -> SessionBackend | None:
        return self._root

    def _set_root(self, backend: SessionBackend | None) -> None:
        """Attach ``backend``, or none: the sessions it takes or lets go of
        relabel the shared server's lease watches.
        """
        previous = self._root
        self._root = backend
        sessions = self._open_sessions
        if sessions is None or previous is backend:
            return
        for gone_or_new in (previous, backend):
            if gone_or_new is not None:
                sessions.note_hold_changed(gone_or_new.session_id)

    def holds_session(self, session_id: str) -> bool:
        root = self._root
        return not self._closed and root is not None and root.session_id == session_id

    async def holder_label(self) -> HolderLabel | None:
        """Who this channel's client is, for a connection the shared server
        refuses a write; None for the process's own channel, which no client
        holds.
        """
        if self._left_turn_session is not None:
            return None
        if self._holder_label is None:
            self._holder_label = await describe_client(self._client_pid)
        return self._holder_label

    def _enforces_ownership(self) -> bool:
        return (
            self._open_sessions is not None and self._open_sessions.enforces_ownership
        )

    async def _ownership_refusal(
        self, method: str, raw_params: dict[str, Any]
    ) -> RequestFailure | None:
        """On the shared server, a write to a session another channel holds,
        or that the process runs with no holder (``_session_ownership``).
        """
        sessions = self._open_sessions
        session_id = named_session(raw_params)
        if (
            sessions is None
            or session_id is None
            or not sessions.enforces_ownership
            or method not in SERVER_METHODS
            or not is_write(method, raw_params)
        ):
            return None
        return await sessions.ownership_refusal(
            session_id, asker=self, taking_back=takes_back(method, raw_params)
        )

    async def _fork_source_settled(self, raw_params: dict[str, Any]) -> None:
        """Under ownership, a fork's source checked again once another
        channel's open of it under way is done, before the store is read: it
        may hold the source by then, as a write's waits find it.
        """
        sessions = self._open_sessions
        source = named_session(raw_params)
        if sessions is None or source is None or not sessions.enforces_ownership:
            return
        await sessions.wait_settled(source)
        refusal = await self._ownership_refusal("session/fork", raw_params)
        if refusal is not None:
            raise refusal

    def _owner_scope_view(self) -> ProcessView:
        """The sessions an owner-wide write may reach from this connection:
        on the shared server, only the one it holds, since every terminal
        without an account shares one owner.
        """
        if not self._enforces_ownership():
            return self._process_view()
        return ProcessView(
            channels=(self,),
            parked={},
            sessions=None,
            stored_titles=self._stored_titles,
        )

    def _process_view(self) -> ProcessView:
        sessions = self._open_sessions
        if sessions is None:
            # Not multiplexed: this channel is all the process serves.
            return ProcessView(
                channels=(self,),
                parked={},
                sessions=None,
                stored_titles=self._stored_titles,
            )
        return process_view(sessions, self._stored_titles)

    async def _stored_titles(self, session_ids: list[str]) -> dict[str, str | None]:
        titles: dict[str, str | None] = {}
        for start in range(0, len(session_ids), _STORED_TITLES_PAGE):
            batch = session_ids[start : start + _STORED_TITLES_PAGE]
            page = await self._session_backend_host.list(
                SessionListParams(
                    session_ids=batch, include_archived=True, limit=len(batch)
                )
            )
            titles |= {
                item.id: item.title or item.preview or None for item in page.items
            }
        return titles

    async def _dispatch_turns_in_flight(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        owner = self._activity_owner()
        left_turns = self._account_left_turns()
        if method == "session/turnsInFlight/read":
            validate_params(TurnsInFlightReadParams, raw_params)
            if owner is None:
                return DispatchResult(TurnsInFlightReadResponse(status="no_account"))
            view = self._process_view()
            here, (there, unanswered) = await asyncio.gather(
                read_process(owner, view, left_turns), self._read_elsewhere(owner)
            )
            read = await merged_read(here, there, view)
            return DispatchResult(
                TurnsInFlightReadResponse(
                    status=self._turns_in_flight_status(read.status),
                    sessions=read.sessions,
                    unanswered=unanswered,
                )
            )
        validate_params(TurnsInFlightInterruptParams, raw_params)
        if owner is None:
            return DispatchResult(TurnsInFlightInterruptResponse(status="no_account"))
        shared = self._enforces_ownership()
        if shared:
            # Left turns run with no holder, and another process's sessions
            # are held there: this connection writes to neither.
            left_turns = None
        if shared:
            stopped_here, left_here, (stopped_there, unanswered) = await asyncio.gather(
                interrupt_process(owner, self._owner_scope_view(), left_turns),
                self._left_to_other_holders(owner),
                self._left_running_elsewhere(owner),
            )
            stopped = merged_stop(stopped_here, [left_here, *stopped_there])
        else:
            stopped_here, (stopped_there, unanswered) = await asyncio.gather(
                interrupt_process(owner, self._owner_scope_view(), left_turns),
                self._interrupt_elsewhere(owner),
            )
            stopped = merged_stop(stopped_here, stopped_there)
        return DispatchResult(
            TurnsInFlightInterruptResponse(
                status=self._turns_in_flight_status(stopped.status),
                sessions=stopped.sessions,
                unanswered=unanswered,
            )
        )

    def _owned_roots(self) -> dict[str, SessionBackend]:
        owner = self._activity_owner()
        if owner is None:
            return {}
        return held_roots(owner, self._owner_scope_view())

    async def _forget_settled_callbacks(self, session_id: str) -> None:
        if self._session_states is not None:
            self._session_states.discard(session_id)
        try:
            removed = await self._settled_callbacks.forget_everywhere((session_id,))
        except Exception:
            logger.warning(
                "Could not remove deleted session %s from settled callbacks",
                session_id,
                exc_info=True,
            )
            return
        if removed and self._session_states is not None:
            self._session_states.tell_all(
                session_id, extra_owner=self._activity_owner(), settled_changed=True
            )

    async def _visible_settled_sessions(
        self, session_ids: set[str]
    ) -> dict[str, PublicSession]:
        visible: dict[str, PublicSession] = {}
        ordered = list(session_ids)
        for start in range(0, len(ordered), _STORED_TITLES_PAGE):
            batch = ordered[start : start + _STORED_TITLES_PAGE]
            page = await self._session_backend_host.list(
                SessionListParams(
                    session_ids=batch, include_archived=False, limit=len(batch)
                )
            )
            for item in page.items:
                visible[item.id] = item
        return visible

    async def _read_pending_callbacks(
        self, params: PendingCallbacksReadParams
    ) -> PendingCallbacksReadResponse:
        """The owner's open callbacks across this process and its peers (on the
        shared server, only those of the session this connection holds), or its
        recently settled callbacks paginated from the shared Vibe home.
        """
        owner = self._activity_owner()
        if owner is None:
            return PendingCallbacksReadResponse()
        if params.status == "settled":
            entries, next_cursor = await self._settled_callbacks.read(
                owner,
                cursor=params.cursor,
                limit=params.limit,
                hydrate_sessions=self._visible_settled_sessions,
            )
            return PendingCallbacksReadResponse(
                entries=entries, next_cursor=next_cursor
            )
        if params.cursor is not None:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "Cursor pagination is only supported for settled callbacks",
            )
        peers = None if self._enforces_ownership() else self._turns_in_flight_peers
        here, (there, unanswered) = await asyncio.gather(
            read_pending_callbacks(self._owned_roots(), self._runtime.session_hosts),
            peers.read_pending_callbacks(owner, self._owner_key() is not None)
            if peers is not None
            else _no_peer_answers(),
        )
        return PendingCallbacksReadResponse(
            entries=oldest_first(
                entry for read in (here, *there) for entry in read.entries
            ),
            unanswered=unanswered,
        )

    async def _answer_pending_callback(
        self, params: PendingCallbackAnswerParams
    ) -> PendingCallbackAnswerResponse:
        """Answered here when this process holds the session, else by the
        multiplexed process that does; on the shared server, only here: a
        session another process has open is held there.
        """
        owner = self._activity_owner()
        here = await answer_pending_callback(
            self._owned_roots(),
            self._runtime.session_hosts,
            params,
            settled=self._settled_callbacks,
            owner=owner,
        )
        peers = None if self._enforces_ownership() else self._turns_in_flight_peers
        if here.reason != "session_not_here" or owner is None or peers is None:
            if here.answered:
                self._tell_settled_changed(owner, params.session_id)
            return here
        there, unanswered = await peers.answer_pending_callback(
            owner, self._owner_key() is not None, params
        )
        return merged_answer(here, there, unanswered)

    def _tell_settled_changed(self, owner: Owner | None, session_id: str) -> None:
        """A listed ask answered here may have been filed in the settled
        history.
        """
        if self._session_states is not None and owner is not None:
            self._session_states.tell(owner, session_id, settled_changed=True)

    async def _read_elsewhere(
        self, owner: Owner
    ) -> tuple[list[TurnsInFlightReadResponse], list[UnansweredProcess]]:
        """What the owner's turns in the other multiplexed processes are."""
        peers = self._turns_in_flight_peers
        if peers is None:
            return [], []
        return await peers.read(owner, self._owner_key() is not None)

    async def _left_to_other_holders(
        self, owner: Owner
    ) -> TurnsInFlightInterruptResponse:
        """On the shared server, the turns this process runs in sessions this
        connection does not hold (another connection's, or one no connection
        holds): ``session/turnsInFlight/read`` lists them, and an interrupt
        from here leaves each to its holder, answered ``running_elsewhere``.
        """
        read = await read_process(owner, self._process_view(), None)
        return TurnsInFlightInterruptResponse(
            status=read.status,
            sessions=[
                StoppedTurnInFlightEntry(
                    session_id=entry.session_id,
                    holder=entry.holder,
                    outcome="running_elsewhere",
                )
                for entry in read.sessions
                if not self.holds_session(entry.session_id)
            ],
        )

    async def _left_running_elsewhere(
        self, owner: Owner
    ) -> tuple[list[TurnsInFlightInterruptResponse], list[UnansweredProcess]]:
        """On the shared server, the other processes' turns, read and left to
        them: each is answered ``running_elsewhere``.
        """
        read, unanswered = await self._read_elsewhere(owner)
        return [
            TurnsInFlightInterruptResponse(
                status=answer.status,
                sessions=[
                    StoppedTurnInFlightEntry(
                        session_id=entry.session_id,
                        holder=entry.holder,
                        outcome="running_elsewhere",
                    )
                    for entry in answer.sessions
                ],
            )
            for answer in read
        ], unanswered

    async def _interrupt_elsewhere(
        self, owner: Owner
    ) -> tuple[list[TurnsInFlightInterruptResponse], list[UnansweredProcess]]:
        peers = self._turns_in_flight_peers
        if peers is None:
            return [], []
        return await peers.interrupt(owner, self._owner_key() is not None)

    def _turns_in_flight_status(self, status: LeftTurnsStatus) -> LeftTurnsStatus:
        """A client with no account is told so: its turns are listed and
        stopped, but none is resumed.
        """
        if self._owner_key() is None:
            return "no_account"
        return self._left_turns_status(status)

    def _owner_key(self) -> Owner | None:
        if self._client_account is None or self._client_info is None:
            return None
        return owner_key(self._client_info, self._client_account)

    def _activity_owner(self) -> Owner | None:
        """Who the sessions of this channel run for, a client with no account
        (offline) included: its turns are its entrypoint's, and match no
        account's. Only an account's turns are listed or resumed.
        """
        if self._client_info is None:
            return None
        owner = self._owner_key()
        return owner or (self._client_info.entrypoint, "", "", "")

    def _left_turn_owner(
        self,
    ) -> tuple[Owner, ResumeOne, OpenSessions, InitializeParams] | None:
        """This connection's owner, and how to resume one of its sessions on a
        channel of its own, initialized as this connection was so that a
        client of the same owner opening the session later attaches to it.
        """
        if (
            self._left_turns is None
            or self._open_left_turn_channel is None
            or self._open_sessions is None
            or self._client_account is None
            or self._client_info is None
        ):
            return None
        params = InitializeParams(
            client_info=self._client_info,
            capabilities=self._client_capabilities.model_copy(
                update={
                    "resume_left_turns": False,
                    "session_states": False,
                    "session_spawn_any_parent": False,
                }
            ),
            account=self._client_account,
        )
        open_channel = self._open_left_turn_channel

        async def resume(session_id: str, left_turn: LeftTurnAction) -> None:
            await open_channel(params, session_id, left_turn)

        return (
            owner_key(self._client_info, self._client_account),
            resume,
            self._open_sessions,
            params,
        )

    def _resume_left_turns(self) -> None:
        found = self._left_turn_owner()
        if (
            found is None
            or self._left_turns is None
            or not self._client_capabilities.resume_left_turns
        ):
            return
        owner, resume, sessions, params = found
        list_on_own_channel = self._list_on_own_channel
        if list_on_own_channel is None:
            return

        # On a channel of the process's own, as its resumes: this connection
        # may have closed by the time the owner's claim lets it list. Listing
        # needs no sign-in, so that channel neither lends nor borrows one.
        listing = params.model_copy(
            update={
                "capabilities": params.capabilities.model_copy(
                    update={"platform_credentials": None}
                )
            }
        )

        async def list_left() -> list[str]:
            return await list_on_own_channel(listing, "turns")

        async def list_loops() -> list[str]:
            return await list_on_own_channel(listing, "loops")

        if self._lacks_process_lender():
            return
        assert self._client_account is not None
        host = self._session_backend_host
        # Only a store shared with other processes needs a claim among them.
        claim = (
            LeftTurnsClaim(owner, host.storage_root)
            if isinstance(host, SessionBackendHostStorageRoot)
            else None
        )
        client_info = self._initialized_client_info()
        host_handler = self._host_handler

        async def report_loop_reopens(done: LoopReopenReport) -> None:
            telemetry = await host_handler.setup_telemetry(client_info)
            # Counts only, no session ids.
            telemetry.send_telemetry_event(
                "vibe.loop_session_reopen.done", done.properties()
            )

        # A client without platform credentials signs in on its own.
        lender: LenderOf = (
            AccountLender(
                self._platform_credential_lenders, account_key(self._client_account)
            )
            if self._platform_credentials is not None
            else SignsInItself()
        )
        self._left_turns.resume_once(
            owner,
            list_left,
            resume,
            sessions,
            lender=lender,
            claim=claim,
            ready=self._first_listing_answered,
        )
        self._register_scheduled_loops(
            owner,
            params=params,
            list_loops=list_loops,
            sessions=sessions,
            lender=lender,
            report_loop_reopens=report_loop_reopens,
        )

    def _register_scheduled_loops(
        self,
        owner: Owner,
        *,
        params: InitializeParams,
        list_loops: Callable[[], Awaitable[list[str]]],
        sessions: OpenSessions,
        lender: LenderOf,
        report_loop_reopens: Callable[[LoopReopenReport], Awaitable[None]],
    ) -> None:
        if (
            self._scheduled_loops is None
            or self._open_loop_channel is None
            or self._left_turns is None
        ):
            return
        open_loop_channel = self._open_loop_channel
        left_turns = self._left_turns

        async def open_and_fire(session_id: str) -> LoopWakeResult:
            return await open_loop_channel(
                params, session_id, interrupt_left_turn=left_turns.is_stopped(owner)
            )

        host = self._session_backend_host
        storage_root = (
            host.storage_root
            if isinstance(host, SessionBackendHostStorageRoot)
            else None
        )
        loop_claim = (
            LoopSchedulerClaim(owner, storage_root)
            if storage_root is not None
            else None
        )

        async def on_carried_on_turn(session_id: str) -> None:
            if left_turns.adopt_carried_on(owner, session_id):
                return
            parked = sessions.parked(session_id)
            if parked is not None and (root := parked.root()) is not None:
                await interrupt_running_turn(root)

        self._scheduled_loops.register_owner(
            owner,
            list_loops=list_loops,
            open_and_fire=open_and_fire,
            sessions=sessions,
            lender=lender,
            storage_root=storage_root,
            claim=loop_claim,
            ready=self._first_listing_answered,
            loop_reopens=LoopReopenReporting(
                report_loop_reopens,
                loops_of=(
                    _stored_loops_of(storage_root) if storage_root is not None else None
                ),
            ),
            on_carried_on_turn=on_carried_on_turn,
        )

    def _lacks_process_lender(self) -> bool:
        """Lends its sign-in only while it is open: a left turn would run on
        it and fail once it closes.
        """
        capability = self._client_capabilities.platform_credentials
        return capability is not None and capability.lifetime != "process"

    def _left_turns_status(self, status: LeftTurnsStatus) -> LeftTurnsStatus:
        if (
            status == "not_resuming"
            and self._client_capabilities.resume_left_turns
            and self._lacks_process_lender()
        ):
            return "needs_process_lender"
        return status

    async def _dispatch_left_turns(
        self, method: str, raw_params: dict[str, Any]
    ) -> DispatchResult:
        owner = self._owner_key()
        # This server resumes no left turns (it is not multiplexed).
        unserved: LeftTurnsStatus = "no_account" if owner is None else "not_resuming"
        if method == "session/leftTurns/read":
            validate_params(LeftTurnsReadParams, raw_params)
            if owner is None or self._left_turns is None:
                return DispatchResult(LeftTurnsReadResponse(status=unserved))
            read = await self._left_turns.read(owner)
            return DispatchResult(
                LeftTurnsReadResponse(
                    status=self._left_turns_status(read.status),
                    turns=[
                        LeftTurnEntry(session_id=turn.session_id, state=turn.state)
                        for turn in read.turns
                    ],
                )
            )
        validate_params(LeftTurnsInterruptParams, raw_params)
        if owner is None or self._left_turns is None:
            return DispatchResult(LeftTurnsInterruptResponse(status=unserved))
        if self._enforces_ownership():
            # Its own left turns run with no holder, so no connection writes
            # to them; another process's are left to it, and so are the turns
            # of another connection of this server.
            activity_owner = self._activity_owner()
            read, here = await asyncio.gather(
                self._left_turns.read(owner),
                self._left_to_other_holders(activity_owner)
                if activity_owner is not None
                else _no_turns_left(),
            )
            left = [
                turn.session_id
                for turn in read.turns
                if turn.state == "running_elsewhere"
            ]
            left += [
                entry.session_id
                for entry in here.sessions
                if entry.session_id not in left
            ]
            return DispatchResult(
                LeftTurnsInterruptResponse(
                    status=self._left_turns_status(read.status),
                    turns=[
                        StoppedLeftTurnEntry(
                            session_id=session_id, outcome="running_elsewhere"
                        )
                        for session_id in left
                    ],
                )
            )
        stopped = await self._left_turns.interrupt(owner)
        return DispatchResult(
            LeftTurnsInterruptResponse(
                status=self._left_turns_status(stopped.status),
                turns=[
                    StoppedLeftTurnEntry(
                        session_id=turn.session_id, outcome=turn.outcome
                    )
                    for turn in stopped.turns
                ],
            )
        )

    def _start_lending(
        self, account: ClientAccount | None
    ) -> PlatformCredentialProvider | None:
        """Lend this channel's sign-in to every session of ``account`` in the
        process, and give this connection a provider that borrows once it is
        gone. A channel without an account neither lends nor borrows.
        """
        own = self._platform_credentials
        self._lending = None
        if own is None or account is None:
            return own
        capability = self._client_capabilities.platform_credentials
        if self._left_turn_session is None:
            self._platform_credential_lenders.register(
                account_key(account),
                own,
                durable=capability is not None and capability.lifetime == "process",
            )
        self._lending = AccountPlatformCredentialProvider(
            own, account=account, lenders=self._platform_credential_lenders
        )
        return self._lending

    def _stop_lending(self, reason: str) -> None:
        """Stop lending, and fail the resolves in flight on this channel now:
        a session borrowing from it retries a live channel instead of waiting
        for this one's shutdown.
        """
        if self._platform_credentials is not None:
            self._platform_credential_lenders.unregister(self._platform_credentials)
        # The client may still answer them while the channel closes: such a
        # late reply is dropped, not a protocol error.
        self._abandoned_platform_credential_requests.update(
            self._platform_credential_requests
        )
        self._fail_platform_credential_requests(reason)

    def _abandon_platform_credential_requests(self, reason: str) -> None:
        self._fail_platform_credential_requests(reason)
        self._abandoned_platform_credential_requests.clear()

    def _fail_platform_credential_requests(self, reason: str) -> None:
        for pending in self._platform_credential_requests.values():
            if not pending.done():
                pending.set_exception(RuntimeError(reason))
        self._platform_credential_requests.clear()

    def _settle_client_request_response(
        self, response: JsonRpcErrorResponse | JsonRpcSuccessResponse
    ) -> bool:
        request_id = response.id
        if type(request_id) is not int:
            return False
        pending = self._client_requests.pop(request_id, None)
        if pending is not None:
            if not pending.answer.done():
                pending.answer.set_result(response)
            return True
        method = self._unanswered_client_requests.pop(request_id, None)
        if method is not None:
            logger.info(
                "%s %s answered after the caller gave up on it: %s",
                method,
                request_id,
                "refused" if isinstance(response, JsonRpcErrorResponse) else "answered",
            )
            return True
        return False

    async def _send_hook_request(
        self,
        transport: JsonRpcTransport,
        payload: dict[str, Any],
        answer: asyncio.Future[JsonRpcErrorResponse | JsonRpcSuccessResponse],
    ) -> None:
        send_task = asyncio.create_task(transport.send(payload))
        try:
            done, _ = await asyncio.wait(
                {send_task, answer}, return_when=asyncio.FIRST_COMPLETED
            )
        except BaseException:
            if not send_task.done():
                send_task.cancel()
            send_task.add_done_callback(_discard_task_result)
            raise
        if send_task in done:
            try:
                send_task.result()
            except Exception as exc:
                raise _ClientUnreachable(str(exc)) from exc
            return
        if not send_task.done():
            send_task.cancel()
        send_task.add_done_callback(_discard_task_result)
        if (exc := answer.exception()) is not None:
            raise exc

    def _parse_incoming_envelope(self, raw_message: object) -> JsonRpcEnvelope | None:
        try:
            return validate_json_rpc_envelope(raw_message)
        except ValidationError as exc:
            if self._fail_malformed_hook_response(raw_message, exc):
                return None
            raise

    def _fail_malformed_hook_response(
        self, raw_message: object, exc: ValidationError
    ) -> bool:
        if not isinstance(raw_message, dict) or "method" in raw_message:
            return False
        request_id = raw_message.get("id")
        if type(request_id) is not int:
            return False
        pending = self._client_requests.get(request_id)
        if pending is not None and pending.method == "hooks/invoke":
            self._client_requests.pop(request_id, None)
            if not pending.answer.done():
                detail = _summarize_validation_error(
                    exc, allowed_fields=_ENVELOPE_FIELD_NAMES
                )
                pending.answer.set_exception(
                    _ClientRequestMalformed(
                        f"The client answered hooks/invoke invalidly: {detail}"
                    )
                )
            return True
        if self._unanswered_client_requests.get(request_id) == "hooks/invoke":
            self._unanswered_client_requests.pop(request_id, None)
            logger.info(
                "hooks/invoke %s answered invalidly after timing out", request_id
            )
            return True
        return False

    def _close_client_hooks(self, reason: str) -> None:
        self._closing_client_hooks = True
        for request_id, pending in list(self._client_requests.items()):
            if pending.method != "hooks/invoke":
                continue
            self._client_requests.pop(request_id, None)
            if not pending.answer.done():
                pending.answer.set_exception(_ClientRequestLost(reason))
        for request_id, method in list(self._unanswered_client_requests.items()):
            if method == "hooks/invoke":
                self._unanswered_client_requests.pop(request_id, None)

    def _abandon_client_requests(self, reason: str) -> None:
        for pending in self._client_requests.values():
            if not pending.answer.done():
                pending.answer.set_exception(_ClientRequestLost(reason))
        self._client_requests.clear()
        self._unanswered_client_requests.clear()

    def _sequence_notification(self, params: ProtocolModel) -> ProtocolModel:
        if not isinstance(params, EventNotificationParams):
            return params
        session_id = _notification_session_id(params)
        event_id = self._event_watermark(session_id) + 1
        self._event_watermarks[session_id] = event_id
        update: dict[str, Any] = {"event_id": event_id}
        if isinstance(params, SessionSnapshotParams | SessionHandoffParams):
            update["state"] = params.state.model_copy(update={"event_id": event_id})
        return params.model_copy(update=update)

    async def _reject_callback(
        self, session_id: str, callback_id: str, message: str
    ) -> None:
        error = CallbackResultError(message=message)
        root = self._root
        if isinstance(root, SessionBackendOpenCallbacks):
            await root.reject_callback_delivery(session_id, callback_id, error)
            return
        raise RuntimeError("The selected backend cannot reject callback delivery")

    async def _send_error(self, request_id: Any, error: ProtocolError) -> None:
        await self._send({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": error.model_dump(mode="json", by_alias=True),
        })

    async def _send(self, message: dict[str, Any]) -> None:
        transport = self._transport
        if transport is None:
            raise RuntimeError("No app-server client is attached")
        await transport.send(message)

    def _disconnect_current_client(self) -> None:
        task = self._serve_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _event_watermark(self, session_id: str) -> int:
        return self._event_watermarks.get(session_id, 0)


def _stored_loops_of(storage_root: Callable[[], Awaitable[Path]]) -> LoopsOf:
    async def loops_of(session_id: str) -> dict[str, float]:
        # Only a store that is gone has no loops; an unreadable one raises.
        path = stored_loops_path(await storage_root(), session_id)
        loops = await asyncio.to_thread(load_stored_loops, path)
        return {loop.id: loop.next_fire_at for loop in loops or ()}

    return loops_of


def _report_stuck_tasks(error: TaskCancelTimeoutError) -> None:
    logger.warning("session/stop left tasks that ignore cancellation: %s", error)
    import sentry_sdk

    with sentry_sdk.new_scope() as scope:
        scope.set_level("warning")
        capture_sentry_exception(
            error,
            fatal=False,
            tags={"vibe_boundary": "session_stop"},
            extras={"pending_tasks": list(error.pending_tasks)},
            fingerprint=["app-server-stuck-task", "session/stop"],
        )


def _init_crash_reporting(client: ClientInfo, *, enabled: bool) -> None:
    init_cli_sentry(
        enabled=enabled,
        headless=client.entrypoint == "programmatic",
        tags={
            "entrypoint": client.entrypoint,
            "client_name": client.name,
            "client_version": client.version,
        },
    )


async def _no_turns_left() -> TurnsInFlightInterruptResponse:
    return TurnsInFlightInterruptResponse(status="not_resuming")


async def _no_peer_answers() -> tuple[
    list[PendingCallbacksReadResponse], list[UnansweredProcess]
]:
    return [], []


async def _resolved(value: bool) -> bool:
    return value


# Conflicts the harness raises because the session is running or held.
_BUSY_HARNESS_CODES = frozenset({"session_busy"})

_ROUTED_SESSION_MUTATION_METHODS = frozenset({
    "session/rename",
    "session/relocate",
    "session/move",
    "session/pin",
    "session/archive",
    "session/markAsSeen",
    "session/markAsUnseen",
})


def _session_busy(session_id: str, process_id: int | None) -> RequestFailure:
    details: dict[str, Any] = {"session_id": session_id}
    if process_id is not None:
        details["process_id"] = process_id
    return RequestFailure(
        ProtocolErrorCode.CONFLICT,
        f"Session is already open: {session_id}",
        {
            "refusal": PEER_REFUSAL_BUSY,
            "harnessCode": "session_busy",
            "details": details,
        },
    )


def _is_session_busy_error(exc: SessionBackendError | RequestFailure) -> bool:
    return (
        exc.code is ProtocolErrorCode.CONFLICT
        and isinstance(exc.data, dict)
        and exc.data.get("harnessCode") in _BUSY_HARNESS_CODES
    )


def _kept_reason(code: ProtocolErrorCode, data: object) -> StorageSessionKeptReason:
    """Why ``storage/sessions/delete`` kept a session its delete refused:
    ``in_use`` only when the session is busy or a host holds it; any other
    conflict, such as a child needing its parent, is ``error``.
    """
    if code is ProtocolErrorCode.NOT_FOUND:
        return "not_found"
    if code is not ProtocolErrorCode.CONFLICT:
        return "error"
    harness_code = data.get("harnessCode") if isinstance(data, dict) else None
    if harness_code is None or harness_code in _BUSY_HARNESS_CODES:
        return "in_use"
    return "error"


def _without_values(exc: Exception) -> Exception:
    if isinstance(exc, ValidationError):
        return UnreadableDataError.from_validation_error(exc)
    return exc


_PLUGIN_PIN_DIAGNOSTICS = frozenset({"plugin_pin_mismatch", "plugin_lock_invalid"})


def _is_plugin_pin_refusal(exc: SessionBackendError) -> bool:
    """A plugin restore refused over its pin: a mismatch or an invalid lock.

    Mostly a plugin or a Vibe version to update, sometimes a Vibe or provider fault.
    """
    if not isinstance(exc.data, dict) or exc.data.get("harnessCode") != (
        "plugin_restore_failed"
    ):
        return False
    details = exc.data.get("details")
    diagnostics = details.get("diagnostics") if isinstance(details, dict) else None
    return isinstance(diagnostics, list) and any(
        isinstance(item, dict) and item.get("code") in _PLUGIN_PIN_DIAGNOSTICS
        for item in diagnostics
    )


def _is_unexpected(exc: SessionBackendError) -> bool:
    """Only internal errors are bugs; other codes are refusals the client explains."""
    return exc.code is ProtocolErrorCode.INTERNAL_ERROR and not exc.expected


def _in_order(*callbacks: Callable[[], None] | None) -> Callable[[], None] | None:
    present = [callback for callback in callbacks if callback is not None]
    if not present:
        return None

    def run() -> None:
        for callback in present:
            callback()

    return run


@dataclass(frozen=True, slots=True)
class _ClientRequest:
    method: str
    answer: asyncio.Future[JsonRpcErrorResponse | JsonRpcSuccessResponse]


class _ClientRequestFailed(Exception):
    def __init__(
        self, message: str, code: str | None = None, *, data: JsonValue = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class _ClientRequestMalformed(_ClientRequestFailed):
    """The client answered a server request with a malformed envelope or payload."""


class _ClientUnreachable(_ClientRequestFailed):
    pass


class _ClientRequestLost(_ClientRequestFailed):
    """The client went away after the request was sent, so it may have acted."""


def _settle_platform_credentials(
    pending: asyncio.Future[PlatformCredentialsResolveResponse],
    response: JsonRpcErrorResponse | JsonRpcSuccessResponse,
) -> None:
    """Settle a credential request without turning a broker failure into a
    connection failure. No response detail is copied into the exception so a
    misbehaving host cannot reflect credential material into logs.
    """
    if pending.done():
        return
    if isinstance(response, JsonRpcErrorResponse):
        pending.set_exception(
            RuntimeError("Desktop platform credential request failed")
        )
        return
    try:
        pending.set_result(
            TypeAdapter(PlatformCredentialsResolveResponse).validate_python(
                response.result, by_alias=True, by_name=False
            )
        )
    except ValidationError:
        pending.set_exception(
            RuntimeError("Desktop returned an invalid platform credential response")
        )


def _initialize_requests_desktop_isolation(params: dict[str, Any]) -> bool:
    """Whether an ``initialize`` payload is a Desktop / host-auth connection.

    Used before ``_initialize`` stores ``_client_info`` so the request-scoped
    API-key policy isolates CLI OIDC for the whole first request.
    """
    client_info = params.get("clientInfo")
    if isinstance(client_info, dict) and client_info.get("entrypoint") == "desktop":
        return True
    capabilities = params.get("capabilities")
    return (
        isinstance(capabilities, dict)
        and capabilities.get("platformCredentials") is not None
    )


def _omits_session_id(method: str, raw_params: dict[str, Any]) -> bool:
    """Whether a method that can answer from either scope named no session.

    `_SESSION_OPTIONAL_METHODS` take an optional session id. When it is absent
    the caller is asking the host, so they must not be routed to an attached
    root: the answer would otherwise depend on whether a session happens to be
    attached, and a `cwd` the host would have honoured would be silently
    dropped. The handler still validates the params it was given.
    """
    return method in _SESSION_OPTIONAL_METHODS and raw_params.get("sessionId") is None


def _notification_session_id(params: EventNotificationParams) -> str:
    return params.session_id


def _declares_client_tool(capabilities: ClientCapabilities, name: str) -> bool:
    return "tools/call" in capabilities.client_tools and any(
        f"{tool.namespace}.{tool.name}" == name
        for tool in capabilities.client_tool_definitions
    )


class _ConnectionClientToolRunner:
    def __init__(self, link: SessionLink) -> None:
        self._link = link

    @property
    def _server(self) -> AppServer:
        return self._link.server

    async def call_tool(self, call: ClientToolCall) -> ClientToolResult:
        caller = call.caller
        if caller is None:
            return ClientToolResult(
                error=ClientToolError("Client tool caller is unavailable")
            )
        # A session attached from another connection keeps the tools it was
        # opened with; the client now connected may not offer them all.
        if not _declares_client_tool(self._server.client_capabilities(), call.name):
            return ClientToolResult(
                error=ClientToolError(
                    f"{call.name} is unavailable: the connected client does not "
                    "offer it",
                    code="client_tool_undeclared",
                )
            )
        params = ClientToolCallParams(
            call_id=call.call_id,
            name=call.name,
            input=call.input,
            tool_call_id=call.tool_call_id,
            caller=ClientToolCallerParams(
                session_id=caller.session_id,
                root_session_id=caller.root_session_id,
                parent_session_id=caller.parent_session_id,
                name=caller.name,
                agent_type=caller.agent_type,
            ),
        )
        try:
            result = await self._server._request_client(
                "tools/call", params, ClientToolCallResponse
            )
        except asyncio.CancelledError:
            transport = self._server._transport
            if transport is not None and self._server._connection_attached:
                try:
                    await transport.send({
                        "jsonrpc": "2.0",
                        "method": "tools/cancel",
                        "params": {"callId": call.call_id},
                    })
                except Exception:
                    pass
            raise
        except _ClientRequestLost as exc:
            return ClientToolResult(
                error=ClientToolError(
                    f"{exc} before the client confirmed the call, so it may or may "
                    "not have run. Check its effect before calling it again.",
                    code="client_tool_unavailable",
                )
            )
        except _ClientRequestFailed as exc:
            return ClientToolResult(
                error=ClientToolError(str(exc), code="client_tool_unavailable")
            )
        return ClientToolResult(
            output=result.output,
            annotations=result.annotations,
            error=ClientToolError(
                result.error.message, result.error.code, result.error.details
            )
            if result.error is not None
            else None,
        )

    async def resolve_permission(
        self, name: str, input_value: JsonValue, caller: ClientToolCaller | None
    ) -> ClientToolPermissionContext:
        if caller is None:
            return ClientToolPermissionContext()
        capabilities = self._server.client_capabilities()
        if "tools/resolvePermission" not in capabilities.client_tools or not (
            _declares_client_tool(capabilities, name)
        ):
            return ClientToolPermissionContext()
        params = ClientToolResolvePermissionParams(
            name=name,
            input=input_value,
            caller=ClientToolCallerParams(
                session_id=caller.session_id,
                root_session_id=caller.root_session_id,
                parent_session_id=caller.parent_session_id,
                name=caller.name,
                agent_type=caller.agent_type,
            ),
        )
        try:
            result = await self._server._request_client(
                "tools/resolvePermission", params, ClientToolResolvePermissionResponse
            )
        except (_ClientRequestLost, _ClientRequestFailed):
            return ClientToolPermissionContext()
        return ClientToolPermissionContext(origin=result.origin, target=result.target)


_ENVELOPE_FIELD_NAMES: frozenset[str] = frozenset({
    "jsonrpc",
    "id",
    "method",
    "params",
    "result",
    "error",
    "code",
    "message",
    "data",
})


def _schema_field_names(model: type[Any]) -> frozenset[str]:
    names: set[str] = set()
    for name, field_info in getattr(model, "model_fields", {}).items():
        names.add(name)
        if field_info.alias:
            names.add(field_info.alias)
        if isinstance(field_info.validation_alias, str):
            names.add(field_info.validation_alias)
    return frozenset(names)


def _summarize_validation_error(
    exc: ValidationError, *, allowed_fields: frozenset[str] = frozenset()
) -> str:
    parts: list[str] = []
    for err in exc.errors(include_input=False, include_url=False)[:5]:
        loc = ".".join(
            str(part)
            for part in err.get("loc", ())
            if isinstance(part, int)
            or (isinstance(part, str) and part in allowed_fields)
        )
        err_type = str(err.get("type", "invalid"))
        parts.append(f"{loc}: {err_type}" if loc else err_type)
    return "; ".join(parts) or "invalid payload"


def _discard_task_result(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()


def _declares_client_hook(capabilities: ClientCapabilities, hook_id: str) -> bool:
    return "hooks/invoke" in capabilities.client_hooks and any(
        hook.id == hook_id for hook in capabilities.client_hook_definitions
    )


class _ConnectionClientHookRunner:
    def __init__(self, link: SessionLink) -> None:
        self._link = link

    @property
    def _server(self) -> AppServer:
        return self._link.server

    async def invoke_hook(
        self, params: ClientHookInvokeParams
    ) -> ClientHookInvokeResponse:
        if not _declares_client_hook(
            self._server.client_capabilities(), params.hook_id
        ):
            raise ClientHookExecutionError(
                f"Client hook {params.hook_id!r} is unavailable: the connected "
                "client does not offer it"
            )
        try:
            return await self._server._request_client(
                "hooks/invoke", params, ClientHookInvokeResponse, sessionless=True
            )
        except _ClientRequestMalformed as exc:
            raise ClientHookMalformedResponseError(str(exc)) from exc
        except _ClientRequestFailed as exc:
            raise ClientHookExecutionError(str(exc)) from exc


async def _local_project_roots() -> list[Path]:
    """Where the bot may start a session: the user's local projects and Vibe's worktrees."""

    def read() -> list[Path]:
        projects = LocalProjectStore().list_projects()
        roots = [root for project in projects for root in project.root_paths]
        return [*roots, WORKTREES_DIR.path]

    return await asyncio.to_thread(read)


class _VibeBotClientRequests:
    """``VibeBotClient`` as requests to this connection's client."""

    def __init__(
        self, server: AppServer, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._server = server
        self._clock = clock
        # Per bot: when its client first said it was still starting, when it
        # last did, and whether a stuck follow was already logged.
        self._starting_since: dict[str, tuple[float, float, bool]] = {}

    async def _ask[ResponseT: ProtocolModel](
        self, method: str, params: ProtocolModel, response_type: type[ResponseT]
    ) -> ResponseT:
        try:
            return await self._server._request_client(
                method, params, response_type, sessionless=True
            )
        except _ClientRequestFailed as exc:
            if exc.code == ProtocolErrorCode.NOT_FOUND:
                raise VibeBotLocalSessionGone(str(exc)) from exc
            raise RuntimeError(str(exc)) from exc

    def session_tools(self) -> bool:
        return self._server._client_capabilities.session_peers

    async def start_local(
        self,
        *,
        bot: str,
        idempotency_key: str,
        thread_id: str,
        prompt: str,
        title: str,
        checkout: dict[str, Any] | None,
        model: str | None = None,
        approval_policy: str | None = None,
    ) -> tuple[str, str | None]:
        response = await self._ask(
            VIBE_BOT_START_LOCAL_METHOD,
            VibeBotStartLocalParams(
                bot_workflow_id=bot,
                idempotency_key=idempotency_key,
                thread_id=thread_id,
                prompt=prompt,
                title=title,
                checkout=checkout,
                starter_session_id=bot_sender_id(bot, thread_id),
                model=model,
                approval_policy=approval_policy,
            ),
            VibeBotStartLocalResponse,
        )
        return response.local_session_id, response.turn_id

    async def send_local(
        self,
        *,
        bot: str,
        local_session_id: str,
        thread_id: str,
        text: str,
        idempotency_key: str,
        delivery: PeerDelivery = "start_turn",
    ) -> str | None:
        response = await self._ask(
            VIBE_BOT_SEND_LOCAL_METHOD,
            VibeBotSendLocalParams(
                bot_workflow_id=bot,
                local_session_id=local_session_id,
                text=text,
                idempotency_key=idempotency_key,
                sender_session_id=bot_sender_id(bot, thread_id),
                delivery=delivery,
            ),
            VibeBotSendLocalResponse,
        )
        return response.turn_id

    async def stop_local(
        self, *, bot: str, local_session_id: str, idempotency_key: str
    ) -> None:
        await self._ask(
            VIBE_BOT_STOP_LOCAL_METHOD,
            VibeBotStopLocalParams(
                bot_workflow_id=bot,
                local_session_id=local_session_id,
                idempotency_key=idempotency_key,
            ),
            VibeBotEmpty,
        )

    async def archive_local(self, *, bot: str, local_session_id: str) -> None:
        await self._ask(
            VIBE_BOT_ARCHIVE_LOCAL_METHOD,
            VibeBotArchiveLocalParams(
                bot_workflow_id=bot, local_session_id=local_session_id
            ),
            VibeBotEmpty,
        )

    async def answer_local(
        self, *, bot: str, local_session_id: str, callback_id: str, option_id: str
    ) -> None:
        await self._ask(
            VIBE_BOT_ANSWER_LOCAL_METHOD,
            VibeBotAnswerLocalParams(
                bot_workflow_id=bot,
                local_session_id=local_session_id,
                callback_id=callback_id,
                option_id=option_id,
            ),
            VibeBotEmpty,
        )

    async def report(self, bot: str, event: dict[str, Any]) -> bool:
        response = await self._ask(
            VIBE_BOT_REPORT_METHOD,
            VibeBotReportParams(bot_workflow_id=bot, event=event),
            VibeBotReportResponse,
        )
        if response.refused is not None:
            raise VibeBotCallRefused(response.refused)
        if response.not_served == "starting":
            self._warn_if_stuck_starting(bot)
        else:
            self._starting_since.pop(bot, None)
        if response.not_served is not None:
            raise VibeBotNotServed(bot, response.not_served)
        return response.duplicate

    def _warn_if_stuck_starting(self, bot: str) -> None:
        now = self._clock()
        since, last, warned = self._starting_since.get(bot, (now, now, False))
        if now - last > _STARTING_GAP_SECONDS:
            since, warned = now, False
        self._starting_since[bot] = (since, now, warned)
        if warned or now - since < _STUCK_STARTING_SECONDS:
            return
        self._starting_since[bot] = (since, now, True)
        logger.warning(
            "A bot is stuck starting on its client; replies owed to it keep being "
            "retried",
            extra={"bot": bot, "seconds": round(now - since)},
        )


def _lists_sessions(raw_params: dict[str, Any]) -> bool:
    """Whether a ``session/list`` is a client's listing of its sessions, not a
    lookup by id, by tree or for its own bookkeeping. A refused one counts.
    """
    try:
        params = validate_params(SessionListParams, raw_params)
    except RequestFailure:
        return True
    return not (
        params.owes_reply
        or params.interrupted
        or params.session_ids is not None
        or params.root_session_id is not None
        or params.parent_session_id is not None
    )
