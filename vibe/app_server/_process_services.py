"""The services one OS process shares across all its channels and sessions.

A multiplexed app server opens one channel per client connection, and each
channel builds its own ``HarnessProcess``. What must be shared by all of them
(a remote value refreshed once for everyone, say) lives here, built once by
the entry point and handed to every ``HarnessProcess``. Never in a module
global: tests then get fresh services each, and a service's lifetime is the
process's, visible at the one place that creates and closes it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import functools
import time
from typing import Literal

from vibe.app_server import _left_turns
from vibe.app_server._background_worker import BackgroundWorker
from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._event_loop_health import LoopHealth
from vibe.app_server._experiments_service import ExperimentsService
from vibe.app_server._http_pool import SharedHttpTransportPool
from vibe.app_server._keep_awake import KeepAwake
from vibe.app_server._left_turns import LeftTurns, ResumeSlots
from vibe.app_server._listed_rows import ListedRows
from vibe.app_server._mcp_auth import MCPAuthenticationService
from vibe.app_server._mcp_discovery_service import MCPDiscoveryService
from vibe.app_server._mcp_stdio_pool_service import MCPStdioPoolService
from vibe.app_server._missing_model_warnings import MissingModelWarnings
from vibe.app_server._model_catalog_service import ModelCatalogService
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._org_config_service import OrgConfigService
from vibe.app_server._otel import ProcessOtel
from vibe.app_server._platform_credential_lenders import PlatformCredentialLenders
from vibe.app_server._pull_request_cache import close_pull_request_cache
from vibe.app_server._released_session_gc import ReleasedSessionCollector
from vibe.app_server._remote_value_service import AccountKey
from vibe.app_server._resident_sessions import ResidentSessions
from vibe.app_server._scheduled_loop_registry import ScheduledLoopRegistry
from vibe.app_server._session_config_cache import SessionConfigCache
from vibe.app_server._session_hosts import SessionHosts
from vibe.app_server._session_lease_poll import SharedSessionLeases
from vibe.app_server._session_states import SessionStatesWatch
from vibe.app_server._settled_callbacks import SettledCallbacksStore
from vibe.app_server._skill_shadows import ShadowWarnings
from vibe.app_server._skill_store_cleanup import SkillStoreCleanup
from vibe.app_server._skill_watch import SharedSkillWatch
from vibe.app_server._storage_usage import StorageUsageService
from vibe.app_server._subscription_index_rebuild import SubscriptionIndexRebuild
from vibe.app_server._target_runtime import TargetRuntimeHosts
from vibe.app_server._turns_in_flight import holding_owners, peer_answerer
from vibe.app_server._turns_in_flight_peers import APP_SERVERS, TurnsInFlightPeers
from vibe.app_server._vibe_bot import (
    VIBE_BOT_CLIENT_ID_FILE,
    VibeBotLocalSessions,
    vibe_bot_session_hosts,
)
from vibe.app_server._workspace_assets import PluginPackageStores, WorkspaceAssetsCache
from vibe.app_server._worktree_housekeeping import WorktreeHousekeeping
from vibe.app_server.connector_catalog import SharedConnectorCatalog
from vibe.core.identity_cache import IdentityCache
from vibe.core.paths import VIBE_HOME
from vibe.core.skills.registry import SharedSkillCatalog
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway


@dataclass(slots=True)
class StartupTiming:
    started_at: float
    entrypoint: Literal["stdio", "multiplex", "agent_socket", "shared"]
    initialize_duration_ms: int | None = None
    reported: bool = False

    def initialized(self) -> None:
        if self.initialize_duration_ms is None:
            self.initialize_duration_ms = max(
                0, int((time.monotonic() - self.started_at) * 1000)
            )

    def take_ready_properties(self) -> dict[str, int | str]:
        if self.reported or self.initialize_duration_ms is None:
            return {}
        self.reported = True
        return {
            "app_server_entrypoint_to_initialize_ms": self.initialize_duration_ms,
            "app_server_entrypoint": self.entrypoint,
        }


@dataclass(frozen=True, slots=True)
class ProcessServices:
    org_config: OrgConfigService
    connector_catalog: SharedConnectorCatalog
    # The OIDC tenant per signed-in user, shared by CLI and Desktop connections.
    oidc_tenants: OidcTenantResolver
    background: BackgroundWorker
    worktrees: WorktreeHousekeeping
    experiments: ExperimentsService
    mcp_discovery: MCPDiscoveryService
    mcp_stdio_pool: MCPStdioPoolService
    mcp_authentication: MCPAuthenticationService
    skill_shadows: ShadowWarnings
    skill_watch: SharedSkillWatch
    missing_models: MissingModelWarnings
    skill_store: SkillStoreCleanup
    subscription_index_rebuild: SubscriptionIndexRebuild
    # Every channel's open sessions, so one channel archives another's.
    open_sessions: OpenSessions
    storage_usage: StorageUsageService
    model_catalog: ModelCatalogService
    # Tells subscribed connections that the config a new session would run may
    # have changed: the org config or the model catalog refreshed, or a
    # session-less setting written.
    config_changes: ConfigChanges
    # The one request that keeps the machine awake while any session runs a turn.
    keep_awake: KeepAwake
    # The bot's local sessions this process runs: a reply owed to the bot
    # reaches it from any connection.
    vibe_bot_sessions: VibeBotLocalSessions
    # The hosts of the sessions this process does not run, over the above.
    session_hosts: SessionHosts
    # Desktop channels by account, so a session whose channel closed borrows
    # its account's sign-in from another.
    platform_credential_lenders: PlatformCredentialLenders
    # Turns an earlier process left mid-flight, resumed once per owner.
    left_turns: LeftTurns
    # The one lease poll every channel's session/lease subscription reads.
    session_leases: SharedSessionLeases
    # Session list rows, so each channel's listing reuses what another read.
    listed_rows: ListedRows
    # Account and identity reads, asked once per account rather than per session.
    account_reads: SharedAccountGateway
    identity: IdentityCache
    # The registry skills listing, read once for every session opening /skills.
    skill_catalog: SharedSkillCatalog
    # How the other multiplexed processes reach this one's turns; started by
    # the multiplexed entry point.
    turns_in_flight_peers: TurnsInFlightPeers
    startup_timing: StartupTiming | None = None
    # The state changes of this process's sessions, told to the connections
    # that listen for them.
    session_states: SessionStatesWatch = field(default_factory=SessionStatesWatch)
    settled_callbacks: SettledCallbacksStore = field(
        default_factory=SettledCallbacksStore
    )
    # The sessions open for clients that can reopen them, so the least recently
    # used idle ones beyond the cap are released whichever channel holds them.
    resident_sessions: ResidentSessions = field(default_factory=ResidentSessions)
    scheduled_loops: ScheduledLoopRegistry = field(
        default_factory=ScheduledLoopRegistry
    )
    target_runtimes: TargetRuntimeHosts = field(default_factory=TargetRuntimeHosts)
    session_configs: SessionConfigCache = field(default_factory=SessionConfigCache)
    resume_slots: ResumeSlots | None = None
    http_pool: SharedHttpTransportPool = field(default_factory=SharedHttpTransportPool)
    workspace_assets: WorkspaceAssetsCache = field(default_factory=WorkspaceAssetsCache)
    plugin_stores: PluginPackageStores = field(default_factory=PluginPackageStores)
    released_session_gc: ReleasedSessionCollector = field(
        default_factory=ReleasedSessionCollector
    )
    otel: ProcessOtel = field(default_factory=ProcessOtel)
    loop_health: LoopHealth = field(default_factory=LoopHealth)

    def invalidate_account(
        self, principal: str | None, *, account: AccountKey | None = None
    ) -> None:
        target = (
            principal
            if principal is not None
            else (account.principal if account is not None else None)
        )
        self.org_config.invalidate_principal(target)
        self.model_catalog.invalidate_principal(target)
        self.experiments.invalidate_principal(target)
        self.connector_catalog.invalidate_principal(target)
        self.account_reads.invalidate_principal(target)
        self.identity.invalidate_principal(target)
        self.skill_catalog.invalidate_principal(target)
        self.session_configs.invalidate_principal(target)
        self.mcp_authentication.invalidate_principal(target)
        self.open_sessions.refresh_experiments_for_auth_change()

    def __post_init__(self) -> None:
        self.org_config.on_changed(lambda _key: self.config_changes.publish())
        self.model_catalog.on_changed(lambda _key: self.config_changes.publish())
        self.skill_watch.on_change(self.workspace_assets.invalidate_path)
        self.session_states.relay_to(self.turns_in_flight_peers.tell_states_changed)
        self.session_states.on_listening_changed(
            self.turns_in_flight_peers.set_listening_states
        )
        self.session_states.owned_by(
            functools.partial(holding_owners, self.open_sessions)
        )
        self.left_turns.on_settled(self.session_states.tell_here)
        if self.target_runtimes._http_pool is None:
            self.target_runtimes._http_pool = self.http_pool
        if self.target_runtimes._otel is None:
            self.target_runtimes._otel = self.otel
        if self.loop_health.open_sessions is None:
            self.loop_health.open_sessions = self.open_sessions
        if self.loop_health.otel is None:
            self.loop_health.otel = self.otel
        self.session_states.record_settled_to(
            self.settled_callbacks, self.session_hosts
        )

    @classmethod
    def create(cls, *, startup_timing: StartupTiming | None = None) -> ProcessServices:
        """The production services; an entry point calls this once."""
        background = BackgroundWorker()
        identity = IdentityCache()
        account_reads = SharedAccountGateway(HttpAccountGateway())
        vibe_bot_sessions = VibeBotLocalSessions(
            client_id_file=VIBE_HOME.path / VIBE_BOT_CLIENT_ID_FILE
        )
        open_sessions = OpenSessions()
        slots = ResumeSlots(
            _left_turns._CONCURRENCY, lambda: _left_turns.LAUNCH_STAGGER_S
        )
        left_turns = LeftTurns(slots=slots)
        scheduled_loops = ScheduledLoopRegistry(slots=slots, left_turns=left_turns)
        session_states = SessionStatesWatch()
        settled_callbacks = SettledCallbacksStore()
        session_hosts = vibe_bot_session_hosts(vibe_bot_sessions)
        http_pool = SharedHttpTransportPool()
        otel = ProcessOtel()
        return cls(
            org_config=OrgConfigService(),
            connector_catalog=SharedConnectorCatalog(
                identity=identity, account_reads=account_reads
            ),
            oidc_tenants=OidcTenantResolver(),
            background=background,
            worktrees=WorktreeHousekeeping(background),
            experiments=ExperimentsService(
                identity=identity, account_reads=account_reads
            ),
            mcp_discovery=MCPDiscoveryService(),
            mcp_stdio_pool=MCPStdioPoolService(),
            mcp_authentication=MCPAuthenticationService(),
            skill_shadows=ShadowWarnings(),
            skill_watch=SharedSkillWatch(),
            missing_models=MissingModelWarnings(),
            skill_store=SkillStoreCleanup(background),
            subscription_index_rebuild=SubscriptionIndexRebuild(background),
            open_sessions=open_sessions,
            storage_usage=StorageUsageService(background),
            model_catalog=ModelCatalogService(),
            config_changes=ConfigChanges(),
            keep_awake=KeepAwake(),
            vibe_bot_sessions=vibe_bot_sessions,
            session_hosts=session_hosts,
            platform_credential_lenders=PlatformCredentialLenders(),
            left_turns=left_turns,
            scheduled_loops=scheduled_loops,
            target_runtimes=TargetRuntimeHosts(http_pool=http_pool, otel=otel),
            session_configs=SessionConfigCache(),
            resume_slots=slots,
            session_states=session_states,
            settled_callbacks=settled_callbacks,
            turns_in_flight_peers=TurnsInFlightPeers(
                peer_answerer(
                    open_sessions,
                    left_turns,
                    session_hosts,
                    session_states,
                    settled_callbacks,
                ),
                VIBE_HOME.path / APP_SERVERS,
                open_sessions.answer_held,
            ),
            startup_timing=startup_timing,
            session_leases=SharedSessionLeases(),
            listed_rows=ListedRows(),
            account_reads=account_reads,
            identity=identity,
            skill_catalog=SharedSkillCatalog(),
            http_pool=http_pool,
            otel=otel,
        )

    async def close(self) -> None:
        self.loop_health.close()
        self.released_session_gc.close()
        # Off the loop: stopping the request waits for its process to exit.
        await asyncio.to_thread(self.keep_awake.close)
        self.resident_sessions.close()
        try:
            await self.turns_in_flight_peers.close()
            await self.settled_callbacks.close()
            if self.resume_slots is not None:
                self.resume_slots.close()
            await self.scheduled_loops.close()
            await self.left_turns.close()
            await self.target_runtimes.close()
            await self.worktrees.close()
            await self.skill_watch.close()
            await self.org_config.close()
            await self.connector_catalog.close()
            await self.experiments.close()
            await self.mcp_discovery.close()
            await self.mcp_stdio_pool.close()
            await self.storage_usage.close()
            await self.model_catalog.close()
            await self.session_leases.close()
            await self.session_configs.close()
            await self.http_pool.close()
            # Its refreshes and its timer forgetting departed accounts.
            await close_pull_request_cache()
            self.workspace_assets.clear()
            self.plugin_stores.clear()
        finally:
            try:
                await self.background.close()
            finally:
                await self.otel.close()


__all__ = ["ProcessServices", "StartupTiming"]
