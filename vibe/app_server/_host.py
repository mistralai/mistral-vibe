from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from vibe.app_server._local_plugins_controller import (
        ConnectorCatalogReader,
        LocalPluginsController,
    )
    from vibe.app_server._local_skills_controller import LocalSkillsController

from vibe.app_server._cached_layers import apply_cached_layers
from vibe.app_server._commands import COMMAND_METHODS, CommandsController
from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._config_errors import USER_CONFIG_ERRORS, user_config_error
from vibe.app_server._config_introspect import (
    PR_ARCHIVE_DEFAULT_FIELD,
    PR_AUTO_FIX_DEFAULT_FIELD,
    PR_AUTO_MERGE_DEFAULT_FIELD,
    TELEMETRY_FIELD,
    locking_layers,
    pr_automation_defaults_view,
    telemetry_setting_view,
)
from vibe.app_server._connection_protocol import ClientInfo
from vibe.app_server._dispatch import (
    DispatchResult,
    RequestFailure,
    method_not_found,
    validate_params,
)
from vibe.app_server._experiments_service import ExperimentsService
from vibe.app_server._history_projection import project_message_history
from vibe.app_server._hooks_editor import HOOKS_METHODS, HooksEditor
from vibe.app_server._local_projects_controller import (
    LOCAL_PROJECT_METHODS,
    LocalProjectsController,
)
from vibe.app_server._missing_layers import MissingLayerFetches
from vibe.app_server._model import ProtocolModel
from vibe.app_server._model_catalog_service import ModelCatalogKey, ModelCatalogService
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._org_config_service import OrgConfigService
from vibe.app_server._project_links import PROJECT_LINK_METHODS, ProjectLinksController
from vibe.app_server._projection import (
    project_config_view,
    project_selection,
    project_skill_summaries,
)
from vibe.app_server._session_config_cache import (
    BuiltSessionConfig,
    SessionConfigCache,
    SessionConfigKey,
)
from vibe.app_server._session_model import active_model_is_pinned
from vibe.app_server._setup import (
    SetupAuthContext,
    SetupRequestHandler,
    _launch_context,
)
from vibe.app_server._sign_in_endpoints import build_session_orchestrator
from vibe.app_server._state import build_stored_public_state, history_page
from vibe.app_server._storage_usage.files import touch_stale_marker
from vibe.app_server._trusted_folders import (
    TRUST_FOLDER_METHODS,
    dispatch_trust_folders,
)
from vibe.app_server._unified_permissions import normalize_client_origin
from vibe.app_server._workspace import (
    WorkspaceTrustError,
    decide_workspace_trust,
    read_untrusted_config_dirs,
    read_workspace_trust,
)
from vibe.app_server._workspace_assets import WorkspaceAssetsCache
from vibe.app_server._worktree_housekeeping import WorktreeHousekeeping
from vibe.app_server.protocol import (
    AgentsListParams,
    AgentsListResponse,
    BrowserDomainAllowParams,
    BrowserDomainAllowResponse,
    ConfigReadParams,
    ConfigReadResponse,
    ConfigSchemaReadParams,
    ConfigSchemaReadResponse,
    EmptyResponse,
    LogLevelReadParams,
    LogLevelResponse,
    PrAutomationDefaultsReadParams,
    PrAutomationDefaultsReadResponse,
    PrAutomationDefaultsUpdateParams,
    PrAutomationDefaultsUpdateResponse,
    ProtocolErrorCode,
    SessionDeleteParams,
    SessionHistoryGetParams,
    SessionHistoryGetResponse,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionTitleUpdateParams,
    SessionTitleUpdateResponse,
    SkillsListParams,
    SkillsListResponse,
    TelemetrySettingReadParams,
    TelemetrySettingReadResponse,
    TelemetrySettingUpdateParams,
    TelemetrySettingUpdateResponse,
    WorkspaceGitBranchChanges,
    WorkspaceGitCheckout,
    WorkspaceGitCheckoutsParams,
    WorkspaceGitCheckoutsResponse,
    WorkspaceLinkedWorktree,
    WorkspaceTrustDecisionParams,
    WorkspaceTrustStatusParams,
    WorkspaceUntrustedConfigParams,
    WorkspaceWorktreeAutoUpdateParams,
    WorkspaceWorktreeAutoUpdateResponse,
    WorkspaceWorktreeLimitUpdateParams,
    WorkspaceWorktreeLimitUpdateResponse,
    WorkspaceWorktreeListParams,
    WorkspaceWorktreeListResponse,
    WorkspaceWorktreePruneParams,
    WorkspaceWorktreePruneResponse,
    WorkspaceWorktreeRemoveConfirmParams,
    WorkspaceWorktreeRemoveResponse,
    WorktreeRemoveOutcome,
)
from vibe.core.agents.manager import AgentManager
from vibe.core.config import VibeConfigSchema
from vibe.core.config._external_monitoring import ExternalMonitoringPolicyLayer
from vibe.core.config._self_hosted import (
    crash_reports_allowed,
    log_self_hosted_services,
)
from vibe.core.config._setting_keys import config_json_schema
from vibe.core.config.builder import InvalidConfigError
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layers.admin import AdminConfigLayer, enforced_keys
from vibe.core.config.layers.environment import EnvironmentLayer
from vibe.core.config.layers.managed import LocalManagedConfigLayer
from vibe.core.config.orchestrator import ConfigOrchestrator, ConfigPatchValidationError
from vibe.core.config.patch import AddOperationPatch
from vibe.core.config.vibe_schema import DEFAULT_PROVIDERS, hidden_config_keys
from vibe.core.git.errors import (
    GitError,
    GitRepositoryNotFoundError,
    GitUnavailableError,
)
from vibe.core.git.repo import GitRepo
from vibe.core.git.worktree import (
    LinkedWorktree,
    ManagedWorktree,
    WorktreeReleaseOutcome,
    WorktreeRepository,
)
from vibe.core.hooks.config import load_hooks_from_fs
from vibe.core.hooks.models import RuntimeHookDefinition
from vibe.core.platform_auth import PlatformCredentialFactory
from vibe.core.platform_auth._mistral import default_platform_credentials
from vibe.core.plugins.unsupported import UnsupportedPart
from vibe.core.session.artifacts import sanitize_artifacts_in_raw_metadata
from vibe.core.session.saved_sessions import (
    delete_saved_session,
    relocate_saved_session,
    update_saved_session_title,
)
from vibe.core.session.session_loader import SessionLoader
from vibe.core.skills.manager import SkillManager
from vibe.core.telemetry.send import TelemetryClient
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.core.types import LLMMessage, SessionMetadata
from vibe.observability.logging import get_log_level_chain, logger
from vibe.setup.auth._auth_mechanism import AuthMechanism
from vibe.utils.session_environment import fallback_cwd

_SETTING_METHODS = frozenset({
    "config/browser_domains/allow",
    "config/pr_automations/read",
    "config/pr_automations/update",
    "config/telemetry/read",
    "config/telemetry/update",
})
LOCAL_SKILL_METHODS = frozenset({
    "skills/local/delete",
    "skills/local/list",
    "skills/local/read",
    "skills/local/setEnabled",
    "skills/local/write",
})
LOCAL_PLUGIN_METHODS = frozenset({
    "plugins/local/details",
    "plugins/local/list",
    "plugins/local/setEnabled",
})

_HOST_METHODS = frozenset({
    "agents/list",
    "config/read",
    "config/schema",
    "diagnostics/logLevel/read",
    *_SETTING_METHODS,
    *PROJECT_LINK_METHODS,
    *LOCAL_PROJECT_METHODS,
    *COMMAND_METHODS,
    "session/delete",
    "session/history/list",
    "session/read",
    # Only reached with no session attached. A live one is routed to its
    # backend, which moves the workspace it is holding; here there is nothing
    # holding it, so the move is the record and nothing else.
    "session/relocate",
    "session/rename",
    "setup/auth-status",
    "setup/sign-out",
    "setup/load-credential",
    "setup/status",
    "setup/store-credential",
    "setup/submit-choices",
    "skills/list",
    *LOCAL_SKILL_METHODS,
    *LOCAL_PLUGIN_METHODS,
    *HOOKS_METHODS,
    "workspace/trust/decision",
    *TRUST_FOLDER_METHODS,
    "workspace/trust/untrustedConfig",
    "workspace/trust/status",
    "workspace/git/checkouts",
    "workspace/git/worktrees/auto/update",
    "workspace/git/worktrees/limit/update",
    "workspace/git/worktrees/list",
    "workspace/git/worktrees/prune",
    "workspace/git/worktrees/remove",
})


def _log_level_response() -> LogLevelResponse:
    """This process's log-level chain, projected to the settings wire."""
    chain = get_log_level_chain()
    return LogLevelResponse(
        session=chain.session,
        env=chain.env,
        config=chain.config,
        effective=chain.effective,
    )


class HostRequestHandler:
    def __init__(  # noqa: PLR0913 - one collaborator per concern, all keyword-only
        self,
        harness_files: HarnessFilesManager,
        *,
        org_config: OrgConfigService,
        worktrees: WorktreeHousekeeping,
        experiments: ExperimentsService,
        model_catalog: ModelCatalogService,
        session_configs: SessionConfigCache,
        credentials: PlatformCredentialFactory | None = None,
        image_fallback: bool = False,
        builtin_plugin_roots: Sequence[Path] | None = None,
        open_sessions: OpenSessions | None = None,
        config_changes: ConfigChanges | None = None,
        connector_catalog: ConnectorCatalogReader | None = None,
        workspace_assets: WorkspaceAssetsCache | None = None,
    ) -> None:
        self._harness_files = harness_files
        # Reached by a setting written without a session; None when nothing
        # else in the process holds a session or listens for config changes.
        self._open_sessions = open_sessions
        self._config_changes = config_changes
        self._org_config = org_config
        self._experiments = experiments
        self._model_catalog = model_catalog
        self._session_configs = session_configs
        self._credentials = credentials or default_platform_credentials
        self._worktrees = worktrees
        self._workspace_assets = workspace_assets
        self._image_fallback = image_fallback
        self._builtin_plugin_roots = builtin_plugin_roots
        self._project_links = ProjectLinksController()
        self._local_projects = LocalProjectsController()
        self._commands = CommandsController()
        self._setup = SetupRequestHandler(
            harness_files, lambda cwd: self._load_orchestrator(self._session_files(cwd))
        )
        self._connector_catalog = connector_catalog
        self._local_skills_controller: LocalSkillsController | None = None
        self._local_plugins_controller: LocalPluginsController | None = None
        self._hooks = HooksEditor(self._harness_files.for_session, self._plugin_hooks)
        self._missing_layers = MissingLayerFetches(
            org_config,
            experiments,
            model_catalog,
            self._credentials,
            session_configs=session_configs,
        )

    @property
    def _local_skills(self) -> LocalSkillsController:
        if self._local_skills_controller is None:
            from vibe.app_server._local_skills_controller import LocalSkillsController

            self._local_skills_controller = LocalSkillsController(
                self._local_skill_files, self._load_orchestrator
            )
        return self._local_skills_controller

    @property
    def _local_plugins(self) -> LocalPluginsController:
        if self._local_plugins_controller is None:
            from vibe.app_server._local_plugins_controller import LocalPluginsController

            self._local_plugins_controller = LocalPluginsController(
                self._local_skill_files,
                self._load_orchestrator,
                self._resolved_builtin_plugin_roots,
                self._connector_catalog,
                self._credentials,
                self._workspace_assets,
            )
        return self._local_plugins_controller

    def handles(self, method: str) -> bool:
        return method in _HOST_METHODS

    def harness_trust_store(self) -> TrustedFoldersManager:
        """The trust a worktree removal asked for no session judges with."""
        return self._harness_files.trust_store

    async def logout(
        self,
        raw_params: dict[str, Any],
        *,
        client_info: ClientInfo,
        clear_oidc: Callable[[], Awaitable[bool]] | None = None,
        desktop_credentials: bool = False,
    ) -> DispatchResult:
        return DispatchResult(
            await self._setup.dispatch(
                "setup/logout",
                raw_params,
                client_info=client_info,
                clear_oidc=clear_oidc,
                desktop_credentials=desktop_credentials,
            )
        )

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        session_id: str | None = None,
        worktree_trust_store: TrustedFoldersManager | None = None,
        client_info: ClientInfo | None = None,
        supported_plugin_parts: frozenset[UnsupportedPart] = frozenset(),
        on_auth_mechanism_selected: Callable[[AuthMechanism], AuthMechanism | None]
        | None = None,
        desktop_credentials: bool = False,
        auth_context: SetupAuthContext | None = None,
    ) -> DispatchResult:
        try:
            response = await self._dispatch(
                method,
                raw_params,
                session_id=session_id,
                client_info=client_info,
                worktree_trust_store=worktree_trust_store,
                supported_plugin_parts=supported_plugin_parts,
                on_auth_mechanism_selected=on_auth_mechanism_selected,
                desktop_credentials=desktop_credentials,
                auth_context=auth_context,
            )
        except USER_CONFIG_ERRORS as exc:
            # The picker reads load the same config a session start does, so they
            # report a config the user can fix the same way.
            error = user_config_error(exc)
            if error is None:
                raise
            raise RequestFailure(error.code, error.message, error.data) from exc
        except InvalidConfigError as exc:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                f"Cannot load the Vibe config. {exc}",
                {"kind": "configuration"},
            ) from exc
        except WorkspaceTrustError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from exc
        except GitError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from exc
        except FileNotFoundError as exc:
            raise RequestFailure(ProtocolErrorCode.NOT_FOUND, str(exc)) from exc
        return DispatchResult(response)

    async def _dispatch(  # noqa: PLR0912 - host-method catalogue
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        session_id: str | None = None,
        worktree_trust_store: TrustedFoldersManager | None = None,
        client_info: ClientInfo | None = None,
        supported_plugin_parts: frozenset[UnsupportedPart] = frozenset(),
        on_auth_mechanism_selected: Callable[[AuthMechanism], AuthMechanism | None]
        | None = None,
        desktop_credentials: bool = False,
        auth_context: SetupAuthContext | None = None,
    ) -> ProtocolModel:
        match method:
            case "config/schema":
                validate_params(ConfigSchemaReadParams, raw_params)
                response: ProtocolModel = config_schema_response()
            case "diagnostics/logLevel/read":
                # The chain is process state: no session needed, the Host
                # answers it for any connection.
                validate_params(LogLevelReadParams, raw_params)
                response = _log_level_response()
            case _ if method in _SETTING_METHODS:
                response = await self._dispatch_setting(method, raw_params)
            case "config/read":
                response = await self._read_config(
                    validate_params(ConfigReadParams, raw_params),
                    client_info=client_info,
                    attached_session_id=session_id,
                )
            case "agents/list":
                response = await self._list_agents(
                    validate_params(AgentsListParams, raw_params),
                    client_info=client_info,
                    attached_session_id=session_id,
                )
            case "skills/list":
                response = await self._list_skills(
                    validate_params(SkillsListParams, raw_params)
                )
            case _ if method in LOCAL_SKILL_METHODS:
                response = await self._local_skills.dispatch(method, raw_params)
            case _ if method in LOCAL_PLUGIN_METHODS:
                response = await self._local_plugins.dispatch(
                    method, raw_params, supported=supported_plugin_parts
                )
            case _ if method in LOCAL_PROJECT_METHODS:
                response = await self._local_projects.dispatch(method, raw_params)
            case _ if method in HOOKS_METHODS:
                response = await self._hooks.dispatch(method, raw_params)
            case _ if method in PROJECT_LINK_METHODS:
                response = await self._project_links.dispatch(method, raw_params)
            case _ if method in COMMAND_METHODS:
                response = await self._commands.dispatch(method, raw_params)
            case _ if method.startswith("setup/"):
                # The server rejects pre-initialize requests, so a live
                # setup call always carries the handshake's client info.
                assert client_info is not None
                response = await self._setup.dispatch(
                    method,
                    raw_params,
                    client_info=client_info,
                    on_auth_mechanism_selected=on_auth_mechanism_selected,
                    desktop_credentials=desktop_credentials,
                    auth_context=auth_context,
                )
            case _ if method.startswith("session/"):
                response = await self._dispatch_session(method, raw_params)
            case _ if method.startswith("workspace/"):
                response = await self._dispatch_workspace(
                    method,
                    raw_params,
                    session_id=session_id,
                    worktree_trust_store=worktree_trust_store,
                )
            case _:
                raise method_not_found(method)
        return response

    async def _dispatch_session(
        self, method: str, raw_params: dict[str, Any]
    ) -> ProtocolModel:
        match method:
            case "session/read":
                params = validate_params(SessionReadParams, raw_params)
                config = await self._load_config(None)
                response: ProtocolModel = await asyncio.to_thread(
                    self._read_session, params, config
                )
            case "session/relocate":
                response = await self._relocate_session(
                    validate_params(SessionRelocateParams, raw_params),
                    await self._load_config(None),
                )
            case "session/delete":
                params = validate_params(SessionDeleteParams, raw_params)
                config = await self._load_config(None)
                await delete_saved_session(params.session_id, config.session_logging)
                response = EmptyResponse()
            case "session/rename":
                params = validate_params(SessionTitleUpdateParams, raw_params)
                config = await self._load_config(None)
                try:
                    metadata = await update_saved_session_title(
                        params.session_id, params.title, config.session_logging
                    )
                except ValueError as exc:
                    if str(exc).startswith("Session not found:"):
                        raise FileNotFoundError(str(exc)) from exc
                    raise RequestFailure(
                        ProtocolErrorCode.INVALID_PARAMS, str(exc)
                    ) from exc
                title = metadata.get("title")
                if not isinstance(title, str):
                    raise RuntimeError("The saved session title was not updated")
                updated_at = metadata.get("end_time")
                response = SessionTitleUpdateResponse(
                    title=title,
                    updated_at=updated_at if isinstance(updated_at, str) else None,
                )
            case "session/history/list":
                params = validate_params(SessionHistoryListParams, raw_params)
                config = await self._load_config(None)
                response = await asyncio.to_thread(self._history_list, params, config)
            case "session/history/get":
                params = validate_params(SessionHistoryGetParams, raw_params)
                config = await self._load_config(None)
                response = await asyncio.to_thread(
                    self._get_session_history, params, config
                )
            case _:
                raise method_not_found(method)
        return response

    async def _list_agents(
        self,
        params: AgentsListParams,
        *,
        client_info: ClientInfo | None,
        attached_session_id: str | None,
    ) -> AgentsListResponse:
        if params.session_id is not None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"Session not found: {params.session_id}"
            )
        orchestrator = await self._load_picker_orchestrator(
            None, client_info=client_info, attached_session_id=attached_session_id
        )
        harness_files = self._harness_files.for_session(self._cwd(None))
        try:
            agents = AgentManager(
                orchestrator,
                None,
                harness_files=harness_files,
                agent_cache=self._workspace_assets,
            )
        except ValueError:
            if not enforced_keys(orchestrator):
                raise
            # The org config leaves no mode this checkout can start: a session
            # start here falls back to local config, so the list does too.
            orchestrator = await self._load_orchestrator(
                self._session_files(None), org_config=False
            )
            agents = AgentManager(
                orchestrator,
                None,
                harness_files=harness_files,
                agent_cache=self._workspace_assets,
            )
        return AgentsListResponse(**project_selection(agents)._asdict())

    async def _list_skills(self, params: SkillsListParams) -> SkillsListResponse:
        """``trust_workspace`` trusts ``cwd`` for this read only, never persisted."""
        if params.session_id is not None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"Session not found: {params.session_id}"
            )
        cwd = self._cwd(params.cwd)
        session_files = self._session_files(params.cwd)
        if params.trust_workspace:
            session_files = session_files.trusting(cwd)
        # Cached layers only: the slash menu waits on this list, and fetching
        # the remote config the picker lacks would hold it for seconds.
        orchestrator = await self._load_orchestrator(session_files)
        from vibe.app_server._plugins import (
            resolve_plugin_skills,
            session_builtin_plugin_roots,
        )
        from vibe.app_server._skills import discover_session_skills

        plugin_skills, plugin_contexts = await resolve_plugin_skills(
            session_files,
            config_orchestrator=orchestrator,
            builtin_plugin_roots=session_builtin_plugin_roots(
                self._resolved_builtin_plugin_roots(),
                minimal_harness_prompt=(
                    orchestrator.config.experimental_minimal_harness_prompt
                ),
            ),
            credentials=self._credentials,
            workspace_assets=self._workspace_assets,
        )
        _issues, projection = await asyncio.to_thread(
            discover_session_skills,
            lambda: orchestrator.config,
            harness_files=session_files,
            plugin_skills=plugin_skills,
            plugin_contexts=plugin_contexts,
            skill_tool_available=True,
            workspace_assets=self._workspace_assets,
        )
        return SkillsListResponse(skills=project_skill_summaries(projection.catalogue))

    async def _read_config(
        self,
        params: ConfigReadParams,
        *,
        client_info: ClientInfo | None,
        attached_session_id: str | None,
    ) -> ConfigReadResponse:
        if params.session_id is not None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"Session not found: {params.session_id}"
            )
        orchestrator = await self._load_picker_orchestrator(
            params.cwd, client_info=client_info, attached_session_id=attached_session_id
        )
        config = orchestrator.config
        # A plan upgrade unlocks models: the picker's read refreshes an old
        # catalog (one showing an upsell is old after 30 s), and
        # `config/changed` tells the client once it lands.
        key = ModelCatalogKey.current(config, self._credentials)
        if params.refresh_model_catalog:
            await self._model_catalog.refreshed_for_picker(key)
            # Built again on what the fetch brought, so the answer lists it.
            orchestrator = await self._load_picker_orchestrator(
                params.cwd,
                client_info=client_info,
                attached_session_id=attached_session_id,
            )
            config = orchestrator.config
        else:
            await self._model_catalog.check_for_picker(key)
        view = project_config_view(
            config,
            active_model_pinned=active_model_is_pinned(orchestrator),
            image_fallback=self._image_fallback,
            credentials=self._credentials,
        )
        session_files = self._harness_files.for_session(self._cwd(params.cwd))

        skill_mgr = SkillManager(
            config_getter=lambda: config, harness_files=session_files
        )
        skills_count = len(skill_mgr.available_skills)
        hooks_count = len(load_hooks_from_fs(harness_files=session_files).hooks)
        mcp_servers_total = len(config.mcp_servers)
        mcp_servers_enabled = sum(
            1 for server in config.mcp_servers if not server.disabled
        )

        return ConfigReadResponse(
            config=view,
            skills_count=skills_count,
            hooks_count=hooks_count,
            mcp_servers_total=mcp_servers_total,
            mcp_servers_enabled=mcp_servers_enabled,
        )

    async def _dispatch_workspace(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        session_id: str | None = None,
        worktree_trust_store: TrustedFoldersManager | None = None,
    ) -> ProtocolModel:
        match method:
            case "workspace/trust/status":
                params = validate_params(WorkspaceTrustStatusParams, raw_params)
                response: ProtocolModel = await asyncio.to_thread(
                    read_workspace_trust,
                    self._cwd(params.cwd),
                    self._harness_files.trust_store,
                )
            case "workspace/trust/decision":
                params = validate_params(WorkspaceTrustDecisionParams, raw_params)
                if params.session_id is not None:
                    raise RequestFailure(
                        ProtocolErrorCode.NOT_FOUND,
                        f"Session not found: {params.session_id}",
                    )
                response = await asyncio.to_thread(
                    decide_workspace_trust,
                    self._cwd(params.cwd),
                    params.decision,
                    self._harness_files.trust_store,
                )
            case "workspace/trust/untrustedConfig":
                params = validate_params(WorkspaceUntrustedConfigParams, raw_params)
                response = await asyncio.to_thread(
                    read_untrusted_config_dirs,
                    self._cwd(params.cwd),
                    self._harness_files.trust_store,
                )
            case _ if method in TRUST_FOLDER_METHODS:
                response = await dispatch_trust_folders(
                    method, raw_params, cwd=self._cwd
                )
            case "workspace/git/worktrees/list":
                params = validate_params(WorkspaceWorktreeListParams, raw_params)
                response = await asyncio.to_thread(
                    worktree_list_response,
                    self._cwd(params.cwd),
                    params.include_details,
                )
            case "workspace/git/worktrees/limit/update":
                params = validate_params(WorkspaceWorktreeLimitUpdateParams, raw_params)
                orchestrator = await self._load_orchestrator(self._session_files(None))
                failures = await orchestrator.set_field(
                    "/worktree_limit",
                    params.limit,
                    reason="desktop worktree retention setting",
                )
                response = WorkspaceWorktreeLimitUpdateResponse(
                    limit=orchestrator.config.worktree_limit,
                    failures=[str(failure) for failure in failures],
                )
            case "workspace/git/worktrees/auto/update":
                params = validate_params(WorkspaceWorktreeAutoUpdateParams, raw_params)
                orchestrator = await self._load_orchestrator(self._session_files(None))
                failures = await orchestrator.set_field(
                    "/auto_worktree",
                    params.auto,
                    reason="desktop worktree placement setting",
                )
                response = WorkspaceWorktreeAutoUpdateResponse(
                    auto=orchestrator.config.auto_worktree,
                    failures=[str(failure) for failure in failures],
                )
            case "workspace/git/worktrees/prune":
                validate_params(WorkspaceWorktreePruneParams, raw_params)
                trust_store = self._harness_files.trust_store
                self._worktrees.sweep(trust_store=trust_store)
                removed = await self._worktrees.prune(
                    await self._worktree_limit(), trust_store=trust_store
                )
                response = WorkspaceWorktreePruneResponse(removed=removed)
            case "workspace/git/checkouts":
                checkouts = validate_params(WorkspaceGitCheckoutsParams, raw_params)
                response = await asyncio.to_thread(
                    git_checkouts_response,
                    checkouts.repo_local_paths,
                    Path(checkouts.session_cwd) if checkouts.session_cwd else None,
                )
            case "workspace/git/worktrees/remove":
                params = validate_params(
                    WorkspaceWorktreeRemoveConfirmParams, raw_params
                )
                response = await asyncio.to_thread(
                    worktree_remove_response,
                    self._cwd(params.cwd),
                    force=params.force,
                    delete_branch=params.delete_branch,
                    session_id=session_id,
                    inspect=params.inspect,
                    trust_store=worktree_trust_store or self._harness_files.trust_store,
                )
            case _:
                raise method_not_found(method)
        return response

    def _read_session(
        self, params: SessionReadParams, config: VibeConfigSchema
    ) -> SessionReadResponse:
        messages, metadata = self._load_session(params.session_id, config)
        public = build_stored_public_state(messages, metadata, params)
        return SessionReadResponse(state=public, last_event_id=public.event_id)

    def _history_list(
        self, params: SessionHistoryListParams, config: VibeConfigSchema
    ) -> SessionHistoryListResponse:
        messages, metadata = self._load_session(params.session_id, config)
        all_history = project_message_history(params.session_id, messages, metadata)
        page = history_page(
            all_history,
            turn_id=params.turn_id,
            before=params.cursor if params.sort_direction == "backward" else None,
            after=params.cursor if params.sort_direction == "forward" else None,
            limit=params.limit,
        )
        return SessionHistoryListResponse(
            items=page.entries,
            next_cursor=(
                page.cursor.before
                if params.sort_direction == "backward"
                else page.cursor.after
            ),
            previous_cursor=(
                page.cursor.after
                if params.sort_direction == "backward"
                else page.cursor.before
            ),
        )

    def _get_session_history(
        self, params: SessionHistoryGetParams, config: VibeConfigSchema
    ) -> SessionHistoryGetResponse:
        messages, metadata = self._load_session(params.session_id, config)
        # Project the full transcript then take the tail: one history entry can
        # span multiple messages (e.g. assistant + tool results), so pre-slicing
        # raw messages would give wrong entry counts. The limit is capped at 500
        # in the protocol, keeping this O(n) scan bounded.
        history = project_message_history(params.session_id, messages, metadata)
        limit = params.history_limit
        return SessionHistoryGetResponse(history=history[-limit:])

    async def _relocate_session(
        self, params: SessionRelocateParams, config: VibeConfigSchema
    ) -> SessionRelocateResponse:
        """Move a session no agent is holding.

        The live path re-roots trust, harness files and the config layer around
        a running loop. None of that exists here, and none of it has to: those
        are derived from the record when the session is next opened. So the
        move is the record, and the answer is the session read back from it.
        """
        _, metadata = await asyncio.to_thread(
            self._load_session, params.session_id, config
        )
        current = (metadata.environment or {}).get("working_directory")
        if not current:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                f"Session has no working directory: {params.session_id}",
            )

        target = Path(params.cwd).expanduser().resolve()
        if not target.is_dir():
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS, f"Not a directory: {target}"
            )
        # As on the live move, any directory will do: the record grants no
        # trust, and the client asks for the destination's before moving.
        await relocate_saved_session(params.session_id, target, config.session_logging)
        # Read back through the same path `session/read` uses, so the state a
        # move answers with is the state a read of the moved session gives.
        read = await asyncio.to_thread(
            self._read_session, SessionReadParams(session_id=params.session_id), config
        )
        return SessionRelocateResponse(state=read.state)

    def _load_session(
        self, session_id: str, config: VibeConfigSchema
    ) -> tuple[list[LLMMessage], SessionMetadata]:
        session_path = SessionLoader.find_session_by_id(
            session_id, config.session_logging
        )
        if session_path is None:
            raise FileNotFoundError(f"Session not found: {session_id}")
        messages, raw_metadata = SessionLoader.load_session(session_path)
        return messages, SessionMetadata.model_validate(
            sanitize_artifacts_in_raw_metadata(raw_metadata, session_dir=session_path)
        )

    async def setup_telemetry(self, client_info: ClientInfo) -> TelemetryClient:
        config = await self._load_config(None)
        return TelemetryClient(
            config_getter=lambda: config,
            launch_context=_launch_context(client_info),
            credentials=self._credentials,
        )

    async def setup_config(self) -> VibeConfigSchema:
        """The resolved user config used by pre-session setup RPCs."""
        return await self._setup.resolved_config()

    async def mistral_api_origin(self) -> str:
        """The origin of the signed-in account's Mistral API (a tenant's own)."""
        provider = (await self._load_config(None)).get_mistral_provider()
        api_base = (provider or DEFAULT_PROVIDERS[0]).api_base
        return api_base.rstrip("/").removesuffix("/v1")

    async def user_config_orchestrator(self) -> ConfigOrchestrator[VibeConfigSchema]:
        """The user's own config, with no project's, as a host read applies it."""
        return await self._load_orchestrator(self._user_config_files())

    def user_config_files(self) -> HarnessFilesManager:
        """The user's own files (config, plugins), with no project's."""
        return self._user_config_files()

    async def _load_config(self, cwd: str | None) -> VibeConfigSchema:
        files = self._session_files(cwd)

        async def build() -> BuiltSessionConfig:
            return await self._build_config(files, org_config=True)

        return await self._session_configs.config(
            SessionConfigKey.of(
                self._cwd(cwd),
                {},
                org_config=True,
                harness_files=files,
                credentials=self._credentials,
            ),
            files,
            self._org_config,
            build,
            self._credentials,
            experiments=self._experiments,
            model_catalog=self._model_catalog,
        )

    async def _worktree_limit(self) -> int:
        return (await self._load_config(None)).worktree_limit

    def _session_files(self, cwd: str | None) -> HarnessFilesManager:
        return self._harness_files.for_session(self._cwd(cwd))

    def _user_config_files(self) -> HarnessFilesManager:
        """The user's own config, with no project's: a setting a client shows
        outside any project.
        """
        return replace(self._session_files(None), sources=("user",))

    async def _update_telemetry(
        self, params: TelemetrySettingUpdateParams
    ) -> TelemetrySettingUpdateResponse:
        """Write ``enable_telemetry`` to the user config.

        Refused while the environment or the org's admin config decides it: the
        write would be reported as saved and change nothing. Once written, the
        sessions already open re-read it, and subscribed clients are told.
        """
        orchestrator = await self._load_orchestrator(self._user_config_files())
        current = telemetry_setting_view(orchestrator)
        if current.locked:
            return TelemetrySettingUpdateResponse(
                setting=current,
                rejected=True,
                reason=_LOCKED_REASONS.get(current.origin, _LOCKED_REASON_FALLBACK),
            )
        failures = await orchestrator.set_field(
            f"/{TELEMETRY_FIELD}", params.enabled, reason="telemetry setting"
        )
        if not failures:
            if self._open_sessions is not None:
                await self._open_sessions.reload_config_files()
            if self._config_changes is not None:
                self._config_changes.publish()
        return TelemetrySettingUpdateResponse(
            setting=telemetry_setting_view(orchestrator),
            failures=[str(failure) for failure in failures],
        )

    async def _dispatch_setting(
        self, method: str, raw_params: dict[str, Any]
    ) -> ProtocolModel:
        match method:
            case "config/browser_domains/allow":
                return await self._allow_browser_domain(
                    validate_params(BrowserDomainAllowParams, raw_params)
                )
            case "config/telemetry/read":
                validate_params(TelemetrySettingReadParams, raw_params)
                return TelemetrySettingReadResponse(
                    setting=telemetry_setting_view(
                        await self._load_orchestrator(self._user_config_files())
                    )
                )
            case "config/telemetry/update":
                return await self._update_telemetry(
                    validate_params(TelemetrySettingUpdateParams, raw_params)
                )
            case "config/pr_automations/read":
                validate_params(PrAutomationDefaultsReadParams, raw_params)
                return PrAutomationDefaultsReadResponse(
                    settings=pr_automation_defaults_view(
                        await self._load_orchestrator(self._user_config_files())
                    )
                )
            case _:
                return await self._update_pr_automation_defaults(
                    validate_params(PrAutomationDefaultsUpdateParams, raw_params)
                )

    @staticmethod
    async def _browser_allowlist_lock_reason(
        orchestrator: ConfigOrchestrator[VibeConfigSchema],
    ) -> str | None:
        locking = locking_layers(orchestrator)
        for layer in orchestrator.layers:
            if layer.name not in locking:
                continue
            raw_tools = (await layer.load()).model_dump(exclude_unset=True).get("tools")
            browser_cfg = (
                raw_tools.get("browser") if isinstance(raw_tools, dict) else None
            )
            if not isinstance(browser_cfg, dict):
                continue
            if browser_cfg.get("permission") == "never":
                return "Browser tools are disabled by a higher configuration layer."
            if "allowlist" in browser_cfg:
                return (
                    "Browser domain allowlist is enforced by a higher "
                    "configuration layer."
                )
        effective_browser = orchestrator.config.tools.get("browser")
        if (
            isinstance(effective_browser, dict)
            and effective_browser.get("permission") == "never"
        ):
            return "Browser tools are disabled in your configuration."
        return None

    async def _allow_browser_domain(
        self, params: BrowserDomainAllowParams
    ) -> BrowserDomainAllowResponse:
        """Persist a canonical HTTP(S) origin to ``[tools.browser] allowlist_extra``.

        Lets Vibe Desktop sync domains the user permanently trusted in Work into
        Code's browser allowlist and immediately reload open sessions.
        """
        canonical = normalize_client_origin(params.origin)
        if canonical is None:
            return BrowserDomainAllowResponse(
                rejected=True, reason="Expected a valid HTTP(S) origin."
            )
        orchestrator = await self._load_orchestrator(self._user_config_files())
        if lock_reason := await self._browser_allowlist_lock_reason(orchestrator):
            return BrowserDomainAllowResponse(
                origin=canonical, rejected=True, reason=lock_reason
            )
        added = False
        malformed = False

        def _append_origin(persisted: Any) -> Any:
            nonlocal added, malformed
            added = False
            malformed = False
            if not isinstance(persisted, list) or not all(
                isinstance(entry, str) for entry in persisted
            ):
                malformed = True
                return persisted
            if any(normalize_client_origin(entry) == canonical for entry in persisted):
                return persisted
            added = True
            return sorted({*persisted, canonical})

        mutation = await orchestrator.mutate_field(
            "/tools/browser/allowlist_extra",
            _append_origin,
            default=[],
            reason="browser domain allowlist",
        )
        for failure in mutation.failures:
            if isinstance(failure, ConfigPatchValidationError):
                return BrowserDomainAllowResponse(
                    origin=canonical, rejected=True, reason=str(failure)
                )
        if malformed:
            return BrowserDomainAllowResponse(
                origin=canonical,
                rejected=True,
                reason="Invalid tools.browser.allowlist_extra entry in user config.",
            )
        if not mutation.failures and added:
            if self._open_sessions is not None:
                await self._open_sessions.reload_config_files()
            if self._config_changes is not None:
                self._config_changes.publish()
        return BrowserDomainAllowResponse(
            origin=canonical,
            added=added and not mutation.failures,
            failures=[str(failure) for failure in mutation.failures],
        )

    async def _update_pr_automation_defaults(
        self, params: PrAutomationDefaultsUpdateParams
    ) -> PrAutomationDefaultsUpdateResponse:
        orchestrator = await self._load_orchestrator(self._user_config_files())
        current = pr_automation_defaults_view(orchestrator)
        writes = [
            (field, value, setting)
            for field, value, setting in (
                (PR_AUTO_FIX_DEFAULT_FIELD, params.auto_fix, current.auto_fix),
                (PR_AUTO_MERGE_DEFAULT_FIELD, params.auto_merge, current.auto_merge),
                (
                    PR_ARCHIVE_DEFAULT_FIELD,
                    params.archive_on_merge,
                    current.archive_on_merge,
                ),
            )
            if value is not None
        ]
        locked = next((setting for _, _, setting in writes if setting.locked), None)
        if locked is not None:
            return PrAutomationDefaultsUpdateResponse(
                settings=current,
                rejected=True,
                reason=_PR_DEFAULT_LOCKED_REASONS.get(
                    locked.origin, _PR_DEFAULT_LOCKED_REASON_FALLBACK
                ),
            )
        failures = await orchestrator.apply_patch(
            [
                AddOperationPatch(path=f"/{field}", value=value)
                for field, value, _ in writes
            ],
            reason="pull request defaults setting",
        )
        if writes and not failures:
            if self._open_sessions is not None:
                await self._open_sessions.reload_config_files()
            if self._config_changes is not None:
                self._config_changes.publish()
        return PrAutomationDefaultsUpdateResponse(
            settings=pr_automation_defaults_view(orchestrator),
            failures=[str(failure) for failure in failures],
        )

    def _local_skill_files(self, project_root: Path | None) -> HarnessFilesManager:
        # The user's own skills follow the user's config, wherever this server runs.
        if project_root is None:
            return self._user_config_files()
        return self._session_files(str(project_root))

    async def _plugin_hooks(
        self, session_files: HarnessFilesManager
    ) -> tuple[RuntimeHookDefinition, ...]:
        """The hooks the plugins a session with *session_files* loads ship."""
        from vibe.app_server._plugins import (
            resolve_plugin_hooks,
            session_builtin_plugin_roots,
        )

        orchestrator = await self._load_orchestrator(session_files)
        return await resolve_plugin_hooks(
            session_files,
            config_orchestrator=orchestrator,
            builtin_plugin_roots=session_builtin_plugin_roots(
                self._resolved_builtin_plugin_roots(),
                minimal_harness_prompt=(
                    orchestrator.config.experimental_minimal_harness_prompt
                ),
            ),
            credentials=self._credentials,
            workspace_assets=self._workspace_assets,
        )

    def _resolved_builtin_plugin_roots(self) -> list[Path]:
        from vibe.app_server._plugins import packaged_builtin_plugin_roots

        if self._builtin_plugin_roots is None:
            return packaged_builtin_plugin_roots()
        return list(self._builtin_plugin_roots)

    async def crash_reports_allowed(self) -> bool:
        """The crash-report gate from local and cached config, never fetched."""
        return crash_reports_allowed(await self._load_config(None))

    async def log_self_hosted_services(self) -> None:
        """Note a self-hosted deployment in ``vibe.log``, from local and cached
        config, never fetched.
        """
        log_self_hosted_services(await self._load_config(None))

    async def _build_config(
        self, session_files: HarnessFilesManager, *, org_config: bool = True
    ) -> BuiltSessionConfig:
        orchestrator = await build_session_orchestrator(
            harness_files=session_files, credentials=self._credentials
        )
        pre_org_config = orchestrator.config
        org_service = self._org_config if org_config else None
        key, tried, failure = await apply_cached_layers(
            orchestrator,
            org_service,
            self._credentials,
            model_catalog=self._model_catalog,
            experiments=self._experiments,
        )
        return BuiltSessionConfig(
            orchestrator,
            pre_org_config=pre_org_config,
            org_config_key=key,
            org_config_tried=tried,
            org_config_failure=failure,
        )

    async def _load_orchestrator(
        self, session_files: HarnessFilesManager, *, org_config: bool = True
    ) -> ConfigOrchestrator[VibeConfigSchema]:
        org_service = self._org_config if org_config else None
        cwd = (session_files.cwd or fallback_cwd()).expanduser().resolve()
        built = await self._session_configs.get(
            SessionConfigKey.of(
                cwd,
                {},
                org_config=org_config,
                harness_files=session_files,
                credentials=self._credentials,
            ),
            session_files,
            org_service,
            lambda: self._build_config(session_files, org_config=org_config),
            self._credentials,
            experiments=self._experiments,
            model_catalog=self._model_catalog,
        )
        return built.config_orchestrator

    async def _load_picker_orchestrator(
        self,
        cwd: str | None,
        *,
        client_info: ClientInfo | None,
        attached_session_id: str | None,
        session_files: HarnessFilesManager | None = None,
    ) -> ConfigOrchestrator[VibeConfigSchema]:
        files = session_files or self._session_files(cwd)
        if attached_session_id is not None:
            # Not the new-session picker: the connection's own session is
            # fetching the same config, and a second fetch would only race it.
            return await self._load_orchestrator(files)
        # The server rejects pre-initialize requests, so a live picker read
        # always carries the handshake's client info.
        assert client_info is not None
        return await self._missing_layers.load(files, client_info)

    @staticmethod
    def _cwd(value: str | None) -> Path:
        return Path(value or fallback_cwd()).expanduser().resolve()


_LOCKED_REASONS = {
    AdminConfigLayer.NAME: "Usage telemetry is enforced by your organization.",
    LocalManagedConfigLayer.NAME: "Usage telemetry is enforced by your organization.",
    ExternalMonitoringPolicyLayer.NAME: (
        "Usage telemetry is enforced by your organization."
    ),
    EnvironmentLayer.NAME: (
        "Usage telemetry is set by the VIBE_ENABLE_TELEMETRY environment variable."
    ),
}
_LOCKED_REASON_FALLBACK = "Usage telemetry is set where this setting cannot change it."
_PR_DEFAULT_LOCKED_REASONS = {
    AdminConfigLayer.NAME: "This default is enforced by your organization.",
    LocalManagedConfigLayer.NAME: "This default is enforced by your organization.",
    EnvironmentLayer.NAME: "This default is set by an environment variable.",
}
_PR_DEFAULT_LOCKED_REASON_FALLBACK = (
    "This default is set where this setting cannot change it."
)


@lru_cache(maxsize=1)
def config_schema_response() -> ConfigSchemaReadResponse:
    schema = config_json_schema(VibeConfigSchema)
    for key in hidden_config_keys(None):
        schema["properties"].pop(key, None)
    encoded = json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()
    version = hashlib.sha256(encoded, usedforsecurity=False).hexdigest()
    return ConfigSchemaReadResponse.model_validate({
        "config_schema_version": f"sha256:{version}",
        "config_schema": schema,
    })


def worktree_list_response(
    cwd: Path, include_details: bool = False
) -> WorkspaceWorktreeListResponse:
    repository_cwd: Path | None = None
    repository_mapped_cwd: Path | None = None
    repository_root: Path | None = None
    listing_cwd = cwd
    try:
        with ExitStack() as stack:
            managed = ManagedWorktree.at(cwd)
            mapping = (
                managed.retained_repository_mapping(cwd)
                if managed is not None
                else None
            )
            if mapping is not None:
                listing_cwd = mapping.cwd
                repository = stack.enter_context(
                    WorktreeRepository.open(mapping.cwd, repository_root=mapping.root)
                )
            else:
                repository = stack.enter_context(WorktreeRepository.open(cwd))
            worktrees = repository.linked()
            # Not gated behind the details flag: it is two stat calls on a
            # repository that is already open, where the details cost a merge
            # base per branch and a second repository object.
            repository_cwd = repository.repository_counterpart
            repository_mapped_cwd = repository.repository_mapped_cwd
            repository_root = repository.root
    except GitRepositoryNotFoundError:
        logger.debug("Skipping worktree listing for non-git path=%s", cwd)
        worktrees = ()
    except GitUnavailableError:
        # app-server is expected to run without git; a host that cannot list
        # worktrees simply has none, so callers should not see invalid_params.
        logger.debug("Skipping worktree listing without git cwd=%s", cwd)
        worktrees = ()

    details = (
        _worktree_details(listing_cwd, worktrees)
        if include_details and worktrees
        else None
    )
    changes = details.changes if details else {}
    return WorkspaceWorktreeListResponse(
        repository_branch=details.repository_branch if details else None,
        repository_cwd=str(repository_cwd) if repository_cwd is not None else None,
        repository_mapped_cwd=(
            str(repository_mapped_cwd) if repository_mapped_cwd is not None else None
        ),
        repository_root=str(repository_root) if repository_root is not None else None,
        worktrees=[
            WorkspaceLinkedWorktree(
                name=worktree.name,
                branch=worktree.branch,
                cwd=str(worktree.path),
                root=str(worktree.root),
                repo_root=str(worktree.repo_root),
                branch_changes=changes.get(worktree.branch),
            )
            for worktree in worktrees
        ],
    )


@dataclass(frozen=True)
class _WorktreeDetails:
    repository_branch: str | None
    changes: dict[str, WorkspaceGitBranchChanges | None]


def _worktree_details(
    cwd: Path, worktrees: Sequence[LinkedWorktree]
) -> _WorktreeDetails:
    """What the listing reports only when a caller renders it.

    The counts come from one checkout rather than one per worktree: every
    worktree is a ref in the same object database, and each repository object
    holds its cat-file children until it is closed.

    The main checkout is opened separately, because it is the one working tree
    this listing never names and asking *it* is the only way to learn which
    branch it is on.
    """
    # `GitRepo.open` raises where the old soft opener answered None; a path that
    # is not a checkout has no details to report either way.
    try:
        checkout = GitRepo.open(cwd)
    except GitError:
        return _WorktreeDetails(repository_branch=None, changes={})
    with checkout:
        changes = {
            worktree.branch: (
                WorkspaceGitBranchChanges(
                    additions=counted.additions, deletions=counted.deletions
                )
                if (counted := checkout.changes_on(worktree.branch)) is not None
                else None
            )
            for worktree in worktrees
        }
    try:
        repository = GitRepo.open(worktrees[0].repo_root)
    except GitError:
        return _WorktreeDetails(repository_branch=None, changes=changes)
    with repository:
        return _WorktreeDetails(repository_branch=repository.branch(), changes=changes)


# The wire vocabulary is spelled out in protocol.py so the app-server clients
# do not depend on core, which leaves this as the one place the two meet.
_WORKTREE_REMOVE_OUTCOMES: dict[WorktreeReleaseOutcome, WorktreeRemoveOutcome] = {
    WorktreeReleaseOutcome.REMOVED: "removed",
    WorktreeReleaseOutcome.KEPT_DIRTY: "kept_dirty",
    WorktreeReleaseOutcome.KEPT_IN_USE: "kept_in_use",
    WorktreeReleaseOutcome.KEPT_UNMANAGED: "kept_unmanaged",
    WorktreeReleaseOutcome.NOT_FOUND: "not_found",
}


def worktree_remove_response(
    cwd: Path,
    force: bool = False,
    delete_branch: bool | None = None,
    session_id: str | None = None,
    inspect: bool = False,
    *,
    trust_store: TrustedFoldersManager | None = None,
) -> WorkspaceWorktreeRemoveResponse:
    managed = ManagedWorktree.at(cwd)
    if managed is None:
        return WorkspaceWorktreeRemoveResponse(outcome="kept_unmanaged")
    # Keeping a worktree is never a fault the caller can act on, and a failed
    # removal leaves the work intact, so report it as kept.
    try:
        # Read before releasing: the caller needs `branch_created` even on the
        # outcomes that keep the worktree, to decide whether to ask about the branch.
        record = managed.claim.read()
        # The asking session's own holder is not "in use" on any path, so the count
        # a caller reports is always the other holders.
        held_by = managed.claim.holders_excluding(session_id)
    except (GitError, OSError) as e:
        logger.warning("Failed to read worktree claim cwd=%s: %s", cwd, e)
        return WorkspaceWorktreeRemoveResponse(outcome="kept_error", reasons=[str(e)])
    branch_created = None if record is None else record.branch_created
    holders = len(held_by)
    # Every failure on every path maps to kept_error: keeping a worktree is
    # never a fault the caller can act on, and a failed probe or removal
    # leaves the work intact, so it is reported as kept.
    try:
        if inspect:
            # The exit prompt's progress line: what a removal would do, asked
            # before anything commits. The probe never mutates the claim.
            release = managed.probe_release(session_id, trust_store=trust_store)
        elif force:
            release = managed.force_release(
                session_id, delete_branch, trust_store=trust_store
            )
        else:
            # The plain call keeps its historical contract: snapshot-then-remove,
            # no holder discount; the caller's own session was never passed
            # before. A deleted session's worktrees are removed by the server
            # itself on delete (``_worktree_deletion``), not through this call.
            release = managed.release(trust_store=trust_store)
    except (GitError, OSError) as e:
        logger.warning(
            "Failed to %s worktree cwd=%s: %s", "probe" if inspect else "remove", cwd, e
        )
        return WorkspaceWorktreeRemoveResponse(
            outcome="kept_error",
            reasons=[str(e)],
            branch_created=branch_created,
            holders=holders,
        )
    if release.outcome is WorktreeReleaseOutcome.REMOVED and not inspect:
        # A scan that still counted the folder now reads stale.
        touch_stale_marker()
    return WorkspaceWorktreeRemoveResponse(
        outcome=_WORKTREE_REMOVE_OUTCOMES[release.outcome],
        root=None if release.root is None else str(release.root),
        branch=release.branch,
        branch_deleted=release.branch_deleted,
        reasons=list(release.reasons),
        branch_created=branch_created,
        holders=holders,
    )


def _contains(parent: Path, descendant: Path) -> bool:
    """Whether *descendant* is *parent* or sits underneath it."""
    return parent == descendant or parent in descendant.parents


# The deepest wins, so a worktree nested inside another is not lost to its
# container.
def _deepest_containing(
    checkouts: Sequence[tuple[Path, str | None]], probe: Path
) -> tuple[Path, str | None] | None:
    matches = [entry for entry in checkouts if _contains(entry[0], probe)]
    return max(matches, key=lambda entry: len(str(entry[0])), default=None)


def _repository_holding(
    roots_by_repo: dict[str, tuple[Path, ...]], session_cwd: Path
) -> str | None:
    """Which linked repository the session is working in, if any of them is.

    A managed worktree lives outside the repository it belongs to, so a
    repository holds the session when its own directory contains the cwd *or*
    one of its worktrees does. The deepest match wins, so a repository linked
    inside another takes the session from its ancestor rather than both
    claiming it. That is what makes this one decision across every repository
    rather than a question each can answer alone.

    Containment is a question about paths, so a repository competes here even
    when git could not be read from it and its worktrees are unknown. Skipping
    it would hand the session to a shallower ancestor and report that
    ancestor's branch for a session that is not in it.
    """
    holder: str | None = None
    depth = -1
    for repo_local_path, roots in roots_by_repo.items():
        for root in (Path(repo_local_path).resolve(), *roots):
            if not _contains(root, session_cwd) or len(str(root)) <= depth:
                continue
            holder = repo_local_path
            depth = len(str(root))
    return holder


def _checkout_for_repo(
    repo_local_path: str,
    repository: WorktreeRepository,
    linked: Sequence[LinkedWorktree],
    checkouts: Sequence[tuple[Path, str | None]],
    session_cwd: Path | None,
) -> WorkspaceGitCheckout:
    probe = (session_cwd or Path(repo_local_path)).resolve()
    status = repository.status()
    # Where the session actually is, across every checkout git reports. The
    # listing below keeps only the managed ones, so asking it alone would name
    # the repository's own branch for a session sitting in a worktree that is
    # detached, prunable, or fails validation.
    holding = _deepest_containing(checkouts, probe)
    # The listing reports linked worktrees only, so a session in the
    # repository's own checkout matches nothing here. It is still on a branch,
    # which is why `worktree` and `branch` are separate fields.
    match = next(
        (worktree for worktree in linked if _contains(worktree.root, probe)), None
    )
    # Per-checkout facts come from the checkout the session is in; the rest are
    # the repository's and read the same from any of them.
    return WorkspaceGitCheckout(
        repo_local_path=repo_local_path,
        ok=True,
        is_primary=session_cwd is not None,
        repo_url=status.repo_url,
        root=str(holding[0] if holding is not None else status.root),
        worktree=match.name if match is not None else None,
        branch=holding[1] if holding is not None else status.branch,
        base_branch=status.base_branch,
    )


def _unreadable_checkout(
    repo_local_path: str, reason: str, *, is_primary: bool
) -> WorkspaceGitCheckout:
    # No path in the message: packaged Desktop forwards warn logs to Sentry as
    # breadcrumbs and its scrubber does not redact paths. The response carries
    # the reason, which reaches only this session's own renderer.
    logger.debug("Failed to read the git checkout of a linked repository")
    return WorkspaceGitCheckout(
        repo_local_path=repo_local_path, ok=False, is_primary=is_primary, message=reason
    )


def git_checkouts_response(
    repo_local_paths: Sequence[str], session_cwd: Path | None
) -> WorkspaceGitCheckoutsResponse:
    """Every repository a project links, read as git.

    Worktrees for all of them first, because whether a repository holds the
    session cannot be decided from any one of them alone. Then each is read for
    status, and only the holder is probed at the session's directory rather
    than at its own root.

    The repositories stay open across both passes, which is the point: the
    listing and the status answer about the same checkout, and each open leaves
    ``git cat-file --batch`` children holding handles into .git until it is
    closed. Opening once per repository rather than once per question is what
    this route exists to do.
    """
    with ExitStack() as stack:
        opened: dict[str, WorktreeRepository] = {}
        linked_by_repo: dict[str, tuple[LinkedWorktree, ...]] = {}
        checkouts_by_repo: dict[str, tuple[tuple[Path, str | None], ...]] = {}
        unreadable: dict[str, str] = {}
        absent: set[str] = set()
        for repo_local_path in repo_local_paths:
            try:
                repository = stack.enter_context(
                    WorktreeRepository.open(Path(repo_local_path))
                )
                linked_by_repo[repo_local_path] = repository.linked()
                checkouts_by_repo[repo_local_path] = repository.checkouts()
                opened[repo_local_path] = repository
            except GitRepositoryNotFoundError:
                # Not a checkout at all, which is not a failure to report: a
                # project may link a directory git knows nothing about, and
                # saying so per repository would put a permanent error in the
                # header. Left out of the answer entirely.
                absent.add(repo_local_path)
            except GitError as exc:
                unreadable[repo_local_path] = str(exc)

        home = (
            _repository_holding(
                {
                    # Every checkout, not the managed subset: a session sitting
                    # in a detached or prunable worktree is still in this
                    # repository, and reading only `linked()` would leave the
                    # repository looking as though it held no session at all.
                    repo_local_path: tuple(
                        root for root, _ in checkouts_by_repo.get(repo_local_path, ())
                    )
                    for repo_local_path in repo_local_paths
                    # A path git knows nothing about is left out of the answer
                    # entirely, so letting it win here would mark nothing
                    # primary and take the header from the repository that
                    # actually holds the session. Unreadable ones stay: they
                    # get an entry, and it can carry the mark.
                    if repo_local_path not in absent
                },
                session_cwd.resolve(),
            )
            if session_cwd is not None
            else None
        )

        checkouts: list[WorkspaceGitCheckout] = []
        for repo_local_path in repo_local_paths:
            if repo_local_path in absent:
                continue
            is_primary = repo_local_path == home
            if (reason := unreadable.get(repo_local_path)) is not None:
                checkouts.append(
                    _unreadable_checkout(repo_local_path, reason, is_primary=is_primary)
                )
                continue
            try:
                checkouts.append(
                    _checkout_for_repo(
                        repo_local_path,
                        opened[repo_local_path],
                        linked_by_repo[repo_local_path],
                        checkouts_by_repo[repo_local_path],
                        session_cwd if is_primary else None,
                    )
                )
            except GitRepositoryNotFoundError:
                continue
            except GitError as exc:
                checkouts.append(
                    _unreadable_checkout(
                        repo_local_path, str(exc), is_primary=is_primary
                    )
                )
        return WorkspaceGitCheckoutsResponse(checkouts=checkouts)
