from __future__ import annotations

import asyncio
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Hashable,
    Iterable,
    Mapping,
    Sequence,
    Set as AbstractSet,
)
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from enum import StrEnum, auto
from functools import partial
import hashlib
import json
from pathlib import Path
import shutil
import stat
import tempfile
import threading
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import JsonValue, ValidationError

from vibe import __version__
from vibe._experimental_harness import (
    create_experimental_harness_host,
    runtime_startup_error,
)
from vibe.app_server._admin_config import (
    OrgConfigAttempt,
    OrgConfigReport,
    OrgConfigSource,
)
from vibe.app_server._agent_types import (
    AgentToolCatalogue,
    AgentToolsFactory,
    AgentTypeSource,
    ResolvedAgentTypes,
    agent_file_issues,
    resolve_agent_types,
    workspace_agent_rejections,
    workspace_agent_types,
)
from vibe.app_server._cached_layers import (
    OIDC_TENANT_UNRESOLVED,
    apply_cached_layers,
    oidc_tenant_unresolved,
    org_config_key,
)
from vibe.app_server._client_hooks import (
    DISABLE_CLIENT_HOOKS_ENV_VAR,
    ClientHookOutcomeSink,
    ClientHookRunner,
    ClientHooks,
    client_hooks_disabled,
    compile_client_hooks,
    with_outcome_recorder,
)
from vibe.app_server._client_provided_tools import (
    ClientToolCall,
    ClientToolCaller,
    ClientToolDeclarationError,
    ClientToolDefinition,
    ClientToolError,
    ClientToolExecutor,
    ClientToolPermissionContext,
    ClientToolPermissionResolver,
    ClientToolResult,
    ClientToolRunner,
    ClientTools,
)
from vibe.app_server._connection_credentials import ConnectionCredentials
from vibe.app_server._connection_protocol import (
    AgentPlugin,
    ClientHookDefinitionParams,
    ClientToolDefinitionParams,
)
from vibe.app_server._credential_selection import (
    MISTRAL_API_KEY_ENV,
    DesktopCredentialUnavailable,
    _uses_extension_oidc,
)
from vibe.app_server._hook_matcher import count_scoped_post_agent_matches
from vibe.app_server._hook_process import HookProcess
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._host_hooks import (
    SESSION_START_CONTEXT_BINDING_ID,
    HostHook,
    HostHooks,
    SessionHooks,
    SessionStartContexts,
    session_start_context_binding,
    session_start_context_handler,
)
from vibe.app_server._http_pool import utility_completion_backend_for
from vibe.app_server._ignored_tool_settings import ignored_tool_settings
from vibe.app_server._imports import build_local_imports_service
from vibe.app_server._large_output_limits import (
    LARGE_OUTPUT_MAX_TOKENS,
    LARGE_OUTPUT_VISIBLE_TOKENS,
)
from vibe.app_server._launch_context import (
    client_launch_context,
    desktop_mcp_client_info,
)
from vibe.app_server._legacy_import import LegacySessionStore
from vibe.app_server._local_client_hooks import merge_client_hooks
from vibe.app_server._pr_attach import pull_request_list_tools_offered
from vibe.app_server._pr_auto_fix import pull_request_tools_offered
from vibe.app_server._projection import (
    project_config_view,
    project_selection,
    project_skill_summaries,
)
from vibe.app_server._provided_tools import (
    TODO_TOOL_NAME,
    effective_web_search_permission,
    enter_worktree_offered,
    has_explicit_web_search_config,
    has_explicit_web_search_permission,
    start_session_offered,
    vibe_tool_groups,
)
from vibe.app_server._runtime_host import stored_runtime_type
from vibe.app_server._runtime_host_port import (
    LOCAL_CONTEXT_CAPABILITIES,
    RuntimeContextCapabilities,
    RuntimeType,
    context_capabilities,
)
from vibe.app_server._session_backend_port import SessionBackendHost
from vibe.app_server._session_backend_services import SessionBackendServices
from vibe.app_server._session_config_cache import (
    BuiltSessionConfig,
    SessionConfigKey,
    principal_for_credentials,
    session_config_inputs,
)
from vibe.app_server._session_model import active_model_is_pinned
from vibe.app_server._session_spawn import (
    ORCHESTRATION_INSTRUCTIONS,
    SpawnModel,
    spawn_models,
)
from vibe.app_server._sign_in_endpoints import (
    apply_sign_in_endpoints,
    build_session_orchestrator,
    sign_in_endpoints,
)
from vibe.app_server._skills import (
    SkillProjection,
    discover_session_skills,
    host_skills,
)
from vibe.app_server._surface_instructions import (
    ClientSurface,
    client_surface,
    with_surface_instructions,
)
from vibe.app_server._unified_scheduled_loops import unified_session_dir
from vibe.app_server._workspace_assets import WorkspaceAssetsCache
from vibe.app_server._worktree_session import session_harness_files
from vibe.app_server.client import AppServerClient
from vibe.app_server.client_tools import ClientToolHandler
from vibe.app_server.connector_catalog import ConnectorCatalogService
from vibe.app_server.models import (
    AgentStatsSnapshot,
    ConfigIssue,
    ConnectorCounts,
    MCPState,
    PublicChildModel,
    ToolSummary,
)
from vibe.app_server.protocol import (
    ClientCapabilities,
    ClientInfo,
    RuntimeSnapshot,
    SessionMCPHttpServer,
    SessionMCPServer,
    SessionMCPStdioServer,
    SessionOptions,
    TransportKind,
)
from vibe.app_server.run_export import HeadlessUsageError, RunOutcome
from vibe.app_server.transport import JsonRpcTransport, memory_transport_pair
from vibe.app_server.web_tools import builtin_open_url_aliases, resolve_web_fetch_source
from vibe.core.agents.manager import AgentManager
from vibe.core.agents.models import AgentProfile, ApprovalPolicyName
from vibe.core.agents.registry import agent_refused_tools, apply_profile_overrides
from vibe.core.config import (
    DefaultConfigLayer,
    GrowthbookLayer,
    MCPHttp,
    MCPServer,
    MCPStaticAuth,
    MCPStdio,
    MCPStreamableHttp,
    MissingAPIKeyError,
    ModelConfig,
    SessionLoggingConfig,
    UtilityFeature,
    VibeConfigSchema,
)
from vibe.core.config._external_monitoring import is_external_monitoring_disabled
from vibe.core.config.admin_config import AdminConfigApplyResult, AdminConfigOutcome
from vibe.core.config.builder import InvalidConfigError
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layers.admin import defines_provider, enforced_keys
from vibe.core.config.layers.managed import local_managed_layer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.shell_timeouts import shell_max_timeout, shell_timeout_seconds
from vibe.core.git.worktree import ManagedWorktree
from vibe.core.hooks.config import load_hooks_from_fs
from vibe.core.hooks.models import (
    HOST_HOOK_TYPES,
    HookConfig,
    HookConfigResult,
    HookFileScope,
    HookProtocol,
    HookSource,
    HookType,
    RuntimeHookDefinition,
)
from vibe.core.llm.completion import CompletionTransport
from vibe.core.llm.completion_budget import CompletionSpendBudget
from vibe.core.llm.reasoning import written_reasoning_levels
from vibe.core.llm.utility_completion import (
    ensure_utility_models_probed,
    select_utility_model,
)
from vibe.core.llm.utility_credentials import UtilityCredentials
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    CachedPrincipal,
    conflicting_oidc_api_key,
    is_mistral_platform_host,
)
from vibe.core.platform_auth._mistral import mistral_credentials
from vibe.core.plugins.unsupported import UnsupportedPart
from vibe.core.prompts import UtilityPrompt
from vibe.core.session.session_permissions import start_restrict_session_log_permissions
from vibe.core.skills.models import SkillInfo, SkillScope
from vibe.core.system_prompt import (
    ProjectContextProvider,
    get_agents_md_section,
    get_commit_signature_section,
    git_bash_form,
)
from vibe.core.telemetry.types import LaunchContext
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.mcp.stdio_defaults import MCPStdioDefaults, mcp_stdio_defaults
from vibe.core.tools.models import ToolPermission
from vibe.core.tools.permissions import PermissionStore
from vibe.core.utils.matching import name_matches, non_blank_patterns
from vibe.core.utils.shell import VIBE_SESSION_ENV
from vibe.observability.logging import logger
from vibe.utils import AgentEntrypoint
from vibe.utils.api_keys import (
    child_process_environ,
    connection_api_key_policy,
    process_keyring_reads,
)
from vibe.utils.http import (
    configure_ssl_context,
    get_server_url_from_api_base,
    harness_client_certificate,
    mcp_user_agent,
    with_user_agent,
)
from vibe.utils.keyring_reads import after_keyring_reads
from vibe.utils.paths import is_dangerous_directory
from vibe.utils.platform import (
    CommandEnvironmentMode as _CommandEnvironmentMode,
    host_command_environment_mode,
)
from vibe.utils.session_environment import (
    SessionEnvironment,
    base_environ_for,
    credential_variables,
    current_session_environment,
    fallback_cwd,
)

_SHORT_SESSION_ID_LENGTH = 8
# A provided tool's result whose JSON is longer than this reaches no one whole today: a program
# gets `tool_result_too_large`, and the Runtime journals a direct call's several times over. It
# is written to the Session's saved outputs as it came.
_OVERSIZED_RESULT_LIMIT_BYTES = 8 * 1024 * 1024
# The Harness Core counts about four characters a token.
_CHARACTERS_PER_TOKEN = 4
# Room under the size above which the Core saves a result, for the indentation of its
# pretty-printed form.
_STAND_IN_MARGIN_CHARACTERS = 1_000


def _stand_in_max_characters() -> int:
    return LARGE_OUTPUT_MAX_TOKENS * _CHARACTERS_PER_TOKEN - _STAND_IN_MARGIN_CHARACTERS


def _web_search_available(
    config: VibeConfigSchema,
    credentials: PlatformCredentialFactory,
    api_key_policy: AbstractContextManager[None],
    *,
    connectors_capable: bool = True,
) -> bool:
    if effective_web_search_permission(config) is ToolPermission.NEVER:
        return False
    if not connectors_capable and not has_explicit_web_search_permission(config):
        return False
    with api_key_policy:
        mistral = mistral_credentials(config, credentials)
    if mistral is None:
        return False
    if not is_mistral_platform_host(
        mistral.provider.api_base
    ) and not has_explicit_web_search_config(config):
        return False
    return True


def _command_tool_name(mode: _CommandEnvironmentMode) -> str:
    """The Vibe tool whose settings configure the command environment's tool."""
    return "bash" if mode == "unix" else mode


def _bash_timeout(
    tool_name: str, overrides: Mapping[str, object] | None
) -> RustBashTimeoutSettings:
    """The command tool's default and maximum timeouts, in seconds, for Core.

    Both as the user set them in the configuration (or the agent profile), or
    Vibe's own when neither is set; the native tool's defaults do not apply.
    Each is read as the config schema reads it at load, exactly, so Core gets
    the number in the config. A default set alone within Vibe's own maximum
    runs under that maximum; other partial pairs are config errors at load.
    """
    from mistralai_vibe_local_harness.vibe import bash_timeout

    overrides = overrides or {}
    seconds = {
        key: shell_timeout_seconds(tool_name, key, overrides[key])
        for key in ("default_timeout", "max_timeout_seconds")
        if overrides.get(key) is not None
    }
    default = seconds.get("default_timeout")
    return bash_timeout(
        default,
        shell_max_timeout(default, seconds.get("max_timeout_seconds")),
        default_setting=f"tools.{tool_name}.default_timeout",
        max_setting=f"tools.{tool_name}.max_timeout_seconds",
    )


def _build_project_context_section(
    config: VibeConfigSchema,
    harness_files: HarnessFilesManager,
    cwd: Path,
    environment: SessionEnvironment | None = None,
) -> str:
    """Replicate the legacy system prompt's project-context block.

    Includes the absolute working directory, git status (branch, main
    branch, porcelain status, recent commits), and any extra working
    directories — the same information ``build_system_prompt`` injects for
    the legacy backend.
    """
    from string import Template

    is_dangerous, reason = is_dangerous_directory(cwd)
    if is_dangerous:
        template = UtilityPrompt.DANGEROUS_DIRECTORY.read()
        return Template(template).safe_substitute(
            reason=reason.lower(), abs_path=cwd.resolve()
        )

    context = ProjectContextProvider(
        config=config.project_context, root_path=cwd, environment=environment
    ).get_full_context()

    cwd_resolved = cwd.resolve()
    return _with_extra_roots(
        context,
        [
            *(
                root
                for root in harness_files.project_roots
                if root.resolve() != cwd_resolved
            ),
            *harness_files.access_roots,
        ],
    )


def _prefetch_project_context(
    config: VibeConfigSchema, cwd: Path, environment: SessionEnvironment | None = None
) -> None:
    # Git runs while the rest of the session is built; derivation waits on it.
    if not config.include_project_context or is_dangerous_directory(cwd)[0]:
        return
    ProjectContextProvider(
        config=config.project_context, root_path=cwd, environment=environment
    ).prefetch_git_status()


def _with_extra_roots(context: str, extra_roots: Sequence[Path]) -> str:
    if not extra_roots:
        return context
    dirs_lines = "\n".join(_extra_root_line(d) for d in extra_roots)
    return (
        f"{context}\n\nAdditional working directories (treated with the same "
        f"file-access permissions as the primary working directory):\n" + dirs_lines
    )


def _extra_root_line(root: Path) -> str:
    if git_bash_path := git_bash_form(root):
        return f" - {root} (Git Bash path: {git_bash_path})"
    return f" - {root}"


def _child_models(
    sources: Iterable[AgentTypeSource],
    model_of: Callable[[Mapping[str, Any]], PublicChildModel | None],
) -> dict[str, PublicChildModel]:
    """The model each agent type declares, by name; a later source takes a name over."""
    models = {source.name: model_of(source.profile.overrides) for source in sources}
    return {name: model for name, model in models.items() if model is not None}


def _agent_profile_prompt(
    profile: AgentProfile,
) -> tuple[str | None, ConfigIssue | None]:
    """The prompt text an agent profile asks for, or why it cannot have it.

    Only a prompt id the profile itself declares is resolved as a file. The id
    the config carries otherwise is a GrowthBook variant the SDK owns, and
    reading a bundled Vibe prompt of the same name would quietly serve the
    legacy text instead.
    """
    from vibe.core.prompts import MissingPromptFileError, load_system_prompt

    prompt_id = profile.overrides.get("system_prompt_id")
    if not isinstance(prompt_id, str) or not prompt_id:
        return None, None
    try:
        return load_system_prompt(prompt_id), None
    except (MissingPromptFileError, ValueError) as error:
        logger.warning("Agent %r: %s", profile.name, error)
        return None, ConfigIssue(
            file=str(profile.source_path or profile.name),
            message=f"Agent '{profile.name}': {error}",
        )


_PLAN_INSTRUCTIONS = """\
## Plans

The user follows long work through your todo list, shown in the turn while it \
runs. Use it without being asked whenever a task has three or more steps, the \
user gives several tasks, or a skill you follow has phases: write the list \
before the first step and advance it as each step finishes. Answer a question \
or make a single quick change without one. Send the first list in a response \
of its own: the turn shows a tool call only once its response completes. The \
list shows only on the reply that wrote it, and a new reply starts with every \
user message, including one sent while you work, and with every turn that \
starts without one, such as a goal continuation or a scheduled run. So at the \
start of every reply that continues an unfinished plan, write the list again, \
in a response of its own, before you continue.
"""

_PROCESS_END_WAKE_INSTRUCTIONS = (
    "## Background process wake-ups\n\n"
    "In this session, a background process that completes or fails wakes you"
    " with its result in a new turn. So do not call `wait` for a background"
    " process, even when the user asks how it goes or to be told when it"
    " finishes: end your turn, say what you started, and report the result in"
    " the turn the process's end starts. This overrides the Background processes"
    " instruction to call `wait`."
)

_HEADLESS_INSTRUCTIONS = """\
## Non-interactive run

No one can answer questions or run commands for you. Your final answer ends the run.
Use the task and available evidence to resolve ambiguity. Make reasonable assumptions
within the authorized scope, and change approach if you get stuck. Complete and verify
the requested work before replying. If a required input or authorization is missing,
finish any independent work and report the blocker. Respect the requested output format."""


_DESKTOP_FILE_LINK_INSTRUCTIONS = """\
## Local Desktop file references

When referring to an existing file in a user-facing response, use a descriptive
Markdown link with an absolute file: URI, for example
[src/main.ts:42](file:///absolute/worktree/src/main.ts#L42). This includes files
outside the current session workspace, such as in /tmp or an additional working
directory, when you created or read them on this computer in this session.
Desktop asks the user before opening those.
Resolve relative paths against the current session workspace, including its
active worktree, not a previous workspace or the original repository checkout.
Use standard file URI syntax: file:///absolute/path on POSIX and
file:///C:/absolute/path on Windows, with forward slashes. Percent-encode spaces
and URI-reserved characters in file names, such as # and %, in the URI.
To point at a line, end the URI with #L42, or #L42-L50 for a range; Files opens
a workspace file at that line. Keep URLs to remote resources as HTTP/HTTPS.
Do not invent paths or use file: links for directories, missing files or remote
sandbox files.
"""


def _filter_skill_names(
    names: Collection[str], *, enabled: Sequence[str], disabled: Sequence[str]
) -> frozenset[str]:
    if enabled:
        patterns = list(enabled)
        return frozenset(name for name in names if name_matches(name, patterns))
    if disabled:
        patterns = list(disabled)
        return frozenset(name for name in names if not name_matches(name, patterns))
    return frozenset(names)


def _growthbook_prompt_allowed(config: VibeConfigSchema) -> bool:
    """Whether GrowthBook prompt overrides may apply to this session.

    A prompt chosen by a layer above GrowthBook (user, project, admin) keeps
    winning over GrowthBook prompt experiments.
    """
    return config.origin_of("system_prompt_id") in {
        None,
        DefaultConfigLayer.NAME,
        GrowthbookLayer.NAME,
    }


def _growthbook_behavior(config: VibeConfigSchema) -> str | None:
    """The behavior GrowthBook sends, or ``None`` to use the variant's.

    Only text the GrowthBook layer supplied counts, and only while no layer
    above it chose ``system_prompt_id``: a prompt the user picked keeps winning
    over an experiment, as it does over the GrowthBook variant.
    """
    if not config.system_prompt_behavior:
        return None
    if config.origin_of("system_prompt_behavior") != GrowthbookLayer.NAME:
        return None
    if not _growthbook_prompt_allowed(config):
        return None
    return config.system_prompt_behavior


def _growthbook_model_system_prompt(
    config: VibeConfigSchema, *, model: ModelConfig | None = None
) -> str | None:
    """The per-model prompt snippet GrowthBook sends for ``model`` (default:
    active model), or ``None``.

    Only entries supplied by the GrowthBook layer count, and only while no
    layer above GrowthBook chose ``system_prompt_id``. Matches ``model`` by
    exact ``alias`` first, then ``name``, then any catalog alias targeting
    that model.
    """
    prompts = config.model_system_prompts
    if not prompts:
        return None
    if config.origin_of("model_system_prompts") != GrowthbookLayer.NAME:
        return None
    if not _growthbook_prompt_allowed(config):
        return None
    if model is None:
        try:
            model = config.get_active_model()
        except ValueError:
            return None
    candidates: list[str] = [model.alias]
    if model.name != model.alias:
        candidates.append(model.name)
    for catalog_alias in config.catalog_model_aliases.get(model.alias, ()):
        if (
            config.catalog_aliases.get(catalog_alias) == model.alias
            and catalog_alias not in candidates
        ):
            candidates.append(catalog_alias)
    for key in candidates:
        raw = prompts.get(key)
        if isinstance(raw, str) and (snippet := raw.strip()):
            return snippet
    return None


def _shows_images(config: VibeConfigSchema, model: ModelConfig | None) -> bool:
    """Whether ``model`` (default: active model) sees the images ``read_file`` returns."""
    if model is None:
        try:
            model = config.get_active_model()
        except ValueError:
            return False
    return model.supports_images is True


def _with_process_lifecycle_guidance(text: str, release: bool, wake: bool) -> str:
    if release:
        from mistralai_vibe_local_harness.vibe import HEADLESS_PROCESS_HANDOFF_GUIDANCE

        return text + HEADLESS_PROCESS_HANDOFF_GUIDANCE
    return f"{text}\n\n{_PROCESS_END_WAKE_INSTRUCTIONS}" if wake else text


def _build_unified_system_instructions(  # noqa: PLR0913 - one input per prompt section
    config: VibeConfigSchema,
    harness_files: HarnessFilesManager,
    *,
    cwd: Path,
    surface: ClientSurface,
    headless: bool = False,
    base: str | None = None,
    extra: str | None = None,
    sandbox_workspace: SandboxWorkspaceContext | None = None,
    sandbox_roots: Sequence[Path] = (),
    project_instructions: str | None = None,
    background_processes: bool = False,
    command_environment: str = "unix",
    local_desktop: bool = False,
    process_end_wake: bool = False,
    release_processes: bool = False,
    todo_plan: bool = False,
    worktree_rule: bool = False,
    orchestration: bool = False,
    loadable_skills: Collection[str] = (),
    model: ModelConfig | None = None,
    apply_shell_guidance: bool = True,
    minimal_harness_prompt: bool | None = None,
    workspace_assets: WorkspaceAssetsCache | None = None,
    environment: SessionEnvironment | None = None,
) -> str:
    """The session's system instructions.

    With ``sandbox_workspace``, the project context and the project AGENTS.md
    docs come from the sandbox the tools run in rather than the host's disk;
    ``sandbox_roots`` are the session's open directories other than the cwd.
    ``project_instructions`` go with the project AGENTS.md docs, ahead of them.
    Only with ``background_processes``, in a ``command_environment`` the
    Harness Core advises the process tools for, does the shell guidance say to
    start long work in the background. ``surface`` picks the block the app
    server appends to the behavior, the client-independent product prompt; a
    ``base`` prompt replaces both. ``loadable_skills`` are the names the
    session's ``skill`` tool can load, the only skills that block points to.
    ``model`` overrides which model's GrowthBook per-model prompt is resolved
    (used for declared subagents pinning their own ``active_model``).
    ``apply_shell_guidance`` can be disabled when the caller (e.g. declared
    subagent binding) applies ``with_shell_guidance`` itself.
    ``environment`` is the session's: the project context's git runs with it.
    """
    from mistralai_vibe_local_harness.vibe import (
        build_vibe_code_system_instructions,
        with_image_guidance,
        with_shell_guidance,
    )

    # The Vibe config layer resolves the GrowthBook system-prompt variant before
    # the experimental Runtime is composed. The behavior is that variant's SDK
    # text, or the text GrowthBook sends in its place, and the surface block
    # follows either. A behavior GrowthBook sends takes the default layout: its
    # variant is whatever the variant experiment assigned, which says nothing
    # of the text. The active agent's own prompt, read off disk, arrives as
    # ``base`` and replaces both. AGENTS.md docs are host-composed custom
    # instructions: the harness core never loads them, so parity with the
    # legacy prompt is restored here. The core appends its capability sections
    # after this text, keeping the docs above skills/plugins in the final
    # prompt.
    growthbook_behavior = _growthbook_behavior(config)
    model_prompt = _growthbook_model_system_prompt(config, model=model)
    sorted_skills = tuple(sorted(set(loadable_skills)))
    auto_worktree = config.auto_worktree if worktree_rule else False
    shows_images = _shows_images(config, model)
    use_minimal_harness_prompt = (
        config.experimental_minimal_harness_prompt or headless
        if minimal_harness_prompt is None
        else minimal_harness_prompt
    )

    def build_base_instructions() -> str:
        if growthbook_behavior is None:
            behavior, variant = (
                build_vibe_code_system_instructions(variant=config.system_prompt_id),
                config.system_prompt_id,
            )
        else:
            behavior, variant = growthbook_behavior, None
        behavior = with_image_guidance(behavior, shows_images=shows_images)
        if model_prompt:
            behavior = f"{behavior}\n\n{model_prompt}"
        root_instructions = base or (
            behavior
            if use_minimal_harness_prompt
            else with_surface_instructions(
                behavior,
                variant=variant,
                surface=surface,
                loadable_skills=sorted_skills,
                final_message=config.experimental_enable_final_message_guidance,
            )
        )
        if headless and not base:
            root_instructions = f"{root_instructions}\n\n{_HEADLESS_INSTRUCTIONS}"
        text = (
            with_shell_guidance(
                root_instructions,
                background_processes=background_processes,
                command_environment=command_environment,
            )
            if apply_shell_guidance
            else root_instructions
        )
        text = _with_process_lifecycle_guidance(
            text, release_processes, process_end_wake
        )
        if local_desktop:
            text = f"{text}\n\n{_DESKTOP_FILE_LINK_INSTRUCTIONS.strip()}"
        if todo_plan:
            text = f"{text}\n\n{_PLAN_INSTRUCTIONS.strip()}"
        if extra:
            text = f"{text}\n\n{extra}"
        if config.include_commit_signature:
            text = f"{text}\n\n{get_commit_signature_section()}"
        if worktree_rule:
            text = f"{text}\n\n{_WORKTREE_RULES[auto_worktree]}"
        if orchestration:
            text = f"{text}\n\n{ORCHESTRATION_INSTRUCTIONS}"
        return text

    if workspace_assets is not None:
        base_key: tuple[object, ...] = (
            growthbook_behavior,
            config.system_prompt_id if growthbook_behavior is None else None,
            model_prompt,
            base,
            surface,
            headless,
            sorted_skills,
            config.experimental_enable_final_message_guidance,
            use_minimal_harness_prompt,
            background_processes,
            command_environment,
            apply_shell_guidance,
            local_desktop,
            process_end_wake,
            release_processes,
            todo_plan,
            extra,
            config.include_commit_signature,
            worktree_rule,
            auto_worktree,
            orchestration,
            shows_images,
        )
        instructions = workspace_assets.get_base_prompt(
            base_key, build_base_instructions
        )
    else:
        instructions = build_base_instructions()

    if config.include_project_context:
        if sandbox_workspace is None:
            project_context = _build_project_context_section(
                config, harness_files, cwd, environment
            )
            project_docs = harness_files.load_project_docs()
        else:
            project_context = _with_extra_roots(
                sandbox_workspace.project_context, sandbox_roots
            )
            project_docs = sandbox_workspace.project_docs
        agents_md_section = get_agents_md_section(
            harness_files.load_user_doc(),
            project_docs,
            project_instructions=project_instructions,
        )

        def build_full_instructions() -> str:
            combined = f"{instructions}\n\n{project_context}"
            if agents_md_section:
                return f"{combined}\n\n{agents_md_section}"
            return combined

        if workspace_assets is not None:
            return workspace_assets.intern_full_prompt(
                instructions,
                project_context,
                agents_md_section or "",
                build_full_instructions,
            )
        return build_full_instructions()
    return instructions


_WORKTREE_RULE_COMMON = """\
Skip all this for questions, reviews and read-only investigation. Once you \
are in a worktree, the choice is settled: keep editing there. When a task \
continues work you started in a worktree, re-enter that one rather than \
creating another."""

# Keyed by the `auto_worktree` setting: off edits the checkout in place, on
# enters a worktree before the first edit. An explicit user request for their
# checkout or for a worktree always wins over both. Neither names the
# checkout's state: reading it takes a `git status`, which would hold up every
# session open, so the agent runs it when it is about to edit.
_WORKTREE_RULES: dict[bool, str] = {
    False: f"""\
## Worktrees

The working directory is the user's own checkout. Make edits in place; call \
`enter_worktree` only when the user asks to work in a worktree. \
{_WORKTREE_RULE_COMMON}""",
    True: f"""\
## Worktrees

The working directory is the user's own checkout. Before the first edit, run \
`git status`: a new worktree starts from the default branch, without the work \
in progress the checkout may hold (a branch other than the default one, or \
uncommitted changes). When the request is about that work (fixing, finishing \
or testing it), edit the checkout in place. Otherwise, unless the user asks to \
work in their checkout, call `enter_worktree` before the first edit and work \
there. {_WORKTREE_RULE_COMMON}""",
}


def _may_leave_for_a_worktree(cwd: Path) -> bool:
    """Whether the agent could move off ``cwd`` into a worktree.

    Not from a directory outside a repository, from one without commits, or
    from a managed worktree. Read from disk without starting git: every
    session open asks.
    """
    from vibe.core.git.errors import GitError
    from vibe.core.git.repo import GitRepo

    if ManagedWorktree.at(cwd) is not None:
        return False
    try:
        with GitRepo.open(cwd) as repository:
            return repository.has_commits_on_disk()
    except (GitError, OSError):
        return False


def _build_launch_context_from_services(
    services: SessionBackendServices,
) -> LaunchContext | None:
    """Read client metadata lazily after the app-server handshake."""
    try:
        client_info = services.client_info()
    except RuntimeError:
        return None
    return client_launch_context(client_info)


def session_spawner_for(services: SessionBackendServices) -> SessionSpawner | None:
    return services if services.client_capabilities().session_spawn else None


def session_peers_for(services: SessionBackendServices) -> SessionPeers | None:
    return services if services.client_capabilities().session_peers else None


def _named_provider(name: str) -> Callable[[VibeConfigSchema], ProviderConfig]:
    """Select a provider by name, so a key always matches its route's endpoint.

    Raising becomes an auth-required state in the credential service.
    """

    def select(config: VibeConfigSchema) -> ProviderConfig:
        provider = next((p for p in config.providers if p.name == name), None)
        if provider is None:
            raise ValueError(f"Provider '{name}' is no longer configured")
        return provider

    return select


def _process_end_wake_offered(
    config: VibeConfigSchema, *, entrypoint: AgentEntrypoint, sandboxed: bool
) -> bool:
    return (
        config.wake_on_process_end
        and config.enable_background_processes
        and entrypoint == "desktop"
        and not sandboxed
    )


def _release_processes_offered(
    config: VibeConfigSchema,
    *,
    entrypoint: AgentEntrypoint,
    headless: bool,
    runtime_type: RuntimeType,
    sandboxed: bool,
    command_environment: _CommandEnvironmentMode,
) -> bool:
    return (
        entrypoint == "programmatic"
        and headless
        and runtime_type == "local"
        and config.headless_keep_processes
        and not sandboxed
        and command_environment == "unix"
        and config.enable_background_processes
    )


def _is_desktop_session(entrypoint: AgentEntrypoint) -> bool:
    """Whether a session is Desktop's, whose work never uses setup's copy of
    ``MISTRAL_API_KEY``: neither under its connection's policy nor in its
    commands, which can run with no connection policy in effect.
    """
    return entrypoint == "desktop"


def _desktop_api_key_policy(
    environment: SessionEnvironment | None = None,
) -> AbstractContextManager[None]:
    """The policy Desktop's work runs under: no CLI OIDC sign-in and no
    setup copy of ``MISTRAL_API_KEY``. ``environment`` is the one its
    connection sent.
    """
    return connection_api_key_policy(
        allow_cli_oidc=False,
        allow_ambient_mistral_api_key=False,
        environment=environment,
    )


def _desktop_child_environ() -> dict[str, str]:
    """A Desktop session's base environment when it has no client
    environment: this process's, read under the Desktop policy.

    One module-level function, so every derivation of a session gets the same
    ``base_env`` and a model switch is still seen as one (``_is_model_switch``
    compares it).
    """
    with _desktop_api_key_policy():
        return child_process_environ()


def _require_mistral_user_token(
    provider: ProviderConfig, selected: CachedPrincipal, env_var: str
) -> None:
    """Require a non-API-key Mistral connection credential, distinguishing an
    unreadable OIDC store or invalid OIDC config from an expired/missing CLI
    OIDC sign-in.
    """
    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )

    if isinstance(selected, CliOidcPlatformCredentialProvider):
        from vibe.setup.auth.auth_state import require_cli_oidc_tokens

        require_cli_oidc_tokens(
            provider, env_var, read_tokens=selected.read_stored_tokens
        )
        return
    if selected.has_credential():
        return
    raise MissingAPIKeyError(env_var, provider.name)


def _require_active_provider_credential(
    config: VibeConfigSchema,
    platform_credentials: PlatformCredentialFactory,
    run_keys: Mapping[str, str] | None,
) -> None:
    """Raise ``MissingAPIKeyError`` when the active provider has no credential,
    or ``ConflictingAuthMechanismError`` when a per-run Mistral API key
    conflicts with an OIDC-configured connection.

    A Mistral provider's model calls send the connection's credential, so it
    is that credential that must exist: a Desktop sign-in, the CLI's own OIDC
    session, or the API key. A Desktop connection without a sign-in starts
    anyway: its first model call reports ``credential_unavailable``, which an
    API key would not fix. Any other provider, and a run that brings its own
    key on an API-key connection, is checked for its key as before.
    """
    try:
        provider = config.get_active_provider()
    except ValueError:
        return
    if not provider.uses_mistral_connection:
        config.require_active_provider_api_key()
        return
    env_var = provider.api_key_env_var
    conflict_env_var = env_var or "MISTRAL_API_KEY"
    selected = platform_credentials(env_var)
    is_user_token = not isinstance(selected, ApiKeyPlatformCredentialProvider)
    if (
        not env_var
        and is_user_token
        and not is_mistral_platform_host(provider.api_base)
    ):
        return
    conflict = conflicting_oidc_api_key(env_var, selected=selected, run_keys=run_keys)
    if conflict is not None:
        raise conflict
    if not is_user_token and bool(run_keys and run_keys.get(conflict_env_var)):
        # API-key connection with a per-run key: the run key satisfies it.
        return
    # Desktop's missing sign-in fails the first model call with its own
    # reason; asking for an API key would be wrong advice.
    if not isinstance(selected, CachedPrincipal) or isinstance(
        selected, DesktopCredentialUnavailable
    ):
        return
    if is_user_token:
        _require_mistral_user_token(provider, selected, conflict_env_var)
    elif env_var and not selected.has_credential():
        from vibe.utils.api_keys import keyring_read_problem

        raise MissingAPIKeyError(
            env_var, provider.name, keyring_error=keyring_read_problem(env_var)
        )


# Clients whose model picker can ask for a missing provider key.
_PICKER_KEY_PROMPT_ENTRYPOINTS: frozenset[AgentEntrypoint] = frozenset({"cli"})


def _check_active_provider_key(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    platform_credentials: PlatformCredentialFactory,
    run_keys: Mapping[str, str] | None,
    entrypoint: AgentEntrypoint,
) -> str | None:
    """Check the active provider's credential at a session start.

    Raises ``MissingAPIKeyError`` when it is missing, except for a provider the
    org config defines that is not on the Mistral connection: then it returns
    the notice to show. Failing the start would drop the whole org config: the
    session starts, and the user adds the key: from the model picker where it
    can ask for one, else in the global ``.env``.
    ``None`` when the credential is there.
    """
    config = orchestrator.config
    try:
        _require_active_provider_credential(config, platform_credentials, run_keys)
    except MissingAPIKeyError as exc:
        if config.get_active_provider().uses_mistral_connection or not defines_provider(
            orchestrator, exc.provider_name
        ):
            raise
        # A keyring read the loop left to a thread may yet find the key: the
        # start runs this check again once it answers (``after_keyring_reads``).
        if not process_keyring_reads().pending(exc.env_key):
            logger.warning(
                "Starting without %s for org config provider %s",
                exc.env_key,
                exc.provider_name,
            )
        if exc.keyring_error:
            return str(exc)
        model = config.get_active_model()
        name = model.display_name or model.alias
        if entrypoint in _PICKER_KEY_PROMPT_ENTRYPOINTS:
            return (
                f"{name} needs {exc.env_key}: add it from the model picker, "
                "or set it and restart Vibe."
            )
        return (
            f"{name} needs {exc.env_key}: set it in {GLOBAL_ENV_FILE.path}, "
            "then restart Vibe."
        )
    return None


def _utility_provider_route(
    provider_cfg: ProviderConfig,
    *,
    session_provider_name: str,
    credentials: ProviderCredentialProvider,
    enabled: bool,
) -> LocalProviderRoute | None:
    """A utility completion's provider destination, or None to reuse the session's.

    Used by the smart-approve classifier. The route
    is set only when the caller enables it and the selected provider differs from
    the session's active provider. Same-provider callers reuse the session adapter
    and its credentials, so the route stays None.
    """
    if not enabled or provider_cfg.name == session_provider_name:
        return None
    from mistralai_vibe_local_harness.vibe import LocalProviderRoute

    return LocalProviderRoute(
        provider=provider_cfg.name,
        backend=str(provider_cfg.backend),
        api_style=provider_cfg.api_style,
        base_url=provider_cfg.api_base,
        credentials=credentials,
        reasoning_field_name=provider_cfg.reasoning_field_name,
        emits_finish_reason=provider_cfg.emits_finish_reason,
        tool_result_images=provider_cfg.sends_tool_result_images,
        extra_headers=with_user_agent(
            provider_cfg.resolved_headers(credential_variables(credentials)),
            provider_cfg.backend,
        ),
        project_id=provider_cfg.project_id,
        region=provider_cfg.region,
    )


def _compaction_model_input_modalities(
    agent: ModelFacts, compaction: ModelFacts
) -> list[RustInputModality] | None:
    """What the compaction model reads, when it differs from the agent model."""
    from mistralai_vibe_local_harness.vibe import rust_input_modalities

    if list(compaction.input_modalities) == list(agent.input_modalities):
        return None
    return rust_input_modalities(compaction.input_modalities)


if TYPE_CHECKING:
    from mistralai_vibe_local_harness.protocol import (
        RustBashTimeoutSettings,
        RustInputModality,
        RustRuntimeBuiltinToolName,
        RustToolGroupDefinition,
    )
    from mistralai_vibe_local_harness.vibe import (
        HelperCrashCount,
        LocalProviderRoute,
        MCPClientInfo,
        ProviderCredentialProvider,
        SandboxAdapter,
    )
    from mistralai_vibe_local_harness.vibe._genai_spans import LocalGenAISpanEvent
    from mistralai_vibe_local_harness.vibe.completion_profile import ModelFacts
    from mistralai_vibe_local_harness.vibe.plugins import DeclaredCompletionRoute
    from vibe.app_server._account import AccountGateway
    from vibe.app_server._agent_socket import AgentSocketMount
    from vibe.app_server._identity import IdentityGateway
    from vibe.app_server._left_turns import (
        LeftTurns,
        ListOnOwnChannel,
        OpenLeftTurnChannel,
        RequestOnOwnChannel,
    )
    from vibe.app_server._local_mcp_tools import LocalMCPTools
    from vibe.app_server._local_projects import LocalProjectStore
    from vibe.app_server._mcp_auth import MCPAuthenticationService
    from vibe.app_server._open_sessions import OpenSessions
    from vibe.app_server._org_config_service import OrgConfigKey, OrgConfigService
    from vibe.app_server._otel import ProcessOtel
    from vibe.app_server._plugin_mcp import PluginMCPCatalog
    from vibe.app_server._plugins import SessionPlugins, UnifiedPluginProvider
    from vibe.app_server._process_services import ProcessServices
    from vibe.app_server._process_settings import ProcessSettings
    from vibe.app_server._provider_credentials import ProviderCredentialService
    from vibe.app_server._sandbox_skills import SandboxSkills
    from vibe.app_server._sandbox_workspace import SandboxWorkspaceContext
    from vibe.app_server._scheduled_loop_registry import (
        LoopWakeResult,
        OpenLoopChannel,
        ScheduledLoopRegistry,
    )
    from vibe.app_server._session_backend_port import (
        ResolvedConnectorCatalog,
        ResolvedMCPCatalog,
    )
    from vibe.app_server._session_peers import SessionPeers
    from vibe.app_server._session_spawn import SessionSpawner
    from vibe.app_server._subagent_permissions import SubagentPermissions
    from vibe.app_server._target_hooks import CompiledHooks as ContextCompiledHooks
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedReadContext,
        UnifiedRuntimeDerivation,
        UnifiedSessionContext,
    )
    from vibe.app_server._unified_import_writer import UnifiedSessionImportWriter
    from vibe.app_server.server import AppServer
    from vibe.core.config import ProviderConfig
    from vibe.core.platform_auth import PlatformCredentialFactory
    from vibe.core.plugins import PluginMCPServerDefinition
    from vibe.core.tools.connectors.connector_registry import ConnectorRegistry


def merge_plugin_mcp_into_catalog(
    catalog: ResolvedMCPCatalog,
    plugin_mcp: PluginMCPCatalog,
    *,
    authentication: MCPAuthenticationService,
    principal_scope: str | None = None,
) -> ResolvedMCPCatalog:
    """Merge plugin-owned MCP servers the harness can run into a config catalog.

    A plugin source whose name a configured server already owns is skipped, so
    the harness runs the config entry. The plugin server's name never reaches
    the merged catalog, and ``plugin_owned_names`` reflects that.
    """
    from vibe.app_server._session_backend_port import (
        ResolvedMCPCatalog as _ResolvedMCPCatalog,
        ResolvedMCPServerConfig,
    )
    from vibe.core.config import MCPStdio
    from vibe.core.skills.models import SkillScope

    configured_names = frozenset(server.name for server in catalog.servers)
    plugin_servers: list[ResolvedMCPServerConfig] = []
    for source in plugin_mcp.sources():
        if source.name in configured_names:
            continue
        server = source.entry.server
        reference = authentication.reference_for(
            server, owner="plugin", principal_scope=principal_scope
        )
        project_plugin = source.entry.definition.scope is SkillScope.PROJECT
        if isinstance(server, MCPStdio):
            argv = server.argv()
            plugin_servers.append(
                ResolvedMCPServerConfig(
                    name=source.name,
                    transport="stdio",
                    url=None,
                    command=argv[0] if argv else None,
                    args=tuple(argv[1:]),
                    cwd=(
                        Path(server.cwd).expanduser().resolve() if server.cwd else None
                    ),
                    env=server.env,
                    authorization=reference,
                    prompt=server.prompt,
                    startup_timeout_s=server.startup_timeout_sec,
                    tool_timeout_s=server.tool_timeout_sec,
                    sampling_enabled=server.sampling_enabled,
                    disabled=server.disabled,
                    disabled_tools=frozenset(server.disabled_tools),
                    project_plugin=project_plugin,
                )
            )
        else:
            plugin_servers.append(
                ResolvedMCPServerConfig(
                    name=source.name,
                    transport=server.transport,
                    url=server.url,
                    command=None,
                    args=(),
                    cwd=None,
                    env={},
                    authorization=reference,
                    prompt=server.prompt,
                    startup_timeout_s=server.startup_timeout_sec,
                    tool_timeout_s=server.tool_timeout_sec,
                    sampling_enabled=server.sampling_enabled,
                    disabled=server.disabled,
                    disabled_tools=frozenset(server.disabled_tools),
                    project_plugin=project_plugin,
                )
            )
    if not plugin_servers:
        return catalog
    all_servers = (*catalog.servers, *plugin_servers)
    payload = [
        {
            "name": server.name,
            "transport": server.transport,
            "url": server.url,
            "command": server.command,
            "args": list(server.args),
            "cwd": str(server.cwd) if server.cwd is not None else None,
            "env": dict(server.env),
            "authorization": {
                "server_name": server.authorization.server_name,
                "server_fingerprint": server.authorization.server_fingerprint,
                "kind": server.authorization.kind,
                "owner": server.authorization.owner,
            },
            "prompt": server.prompt,
            "startup_timeout_s": server.startup_timeout_s,
            "tool_timeout_s": server.tool_timeout_s,
            "sampling_enabled": server.sampling_enabled,
            "disabled": server.disabled,
            "disabled_tools": sorted(server.disabled_tools),
            "project_plugin": server.project_plugin,
        }
        for server in all_servers
    ]
    revision = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return _ResolvedMCPCatalog(revision=revision, servers=all_servers)


def plugin_owned_names(catalog: ResolvedMCPCatalog) -> frozenset[str]:
    """Names in a merged catalog that a plugin owns, not a config entry.

    Derived from the catalog the harness was actually configured with, so a
    name a configured server won is absent here even though a plugin source
    declared it. This is the set the authorization adapter needs to route
    ``owner`` on references the harness sends back.
    """
    return frozenset(
        server.name
        for server in catalog.servers
        if server.authorization.owner == "plugin"
    )


@dataclass(frozen=True, slots=True)
class NewSessionIntent:
    pass


@dataclass(frozen=True, slots=True)
class ContinueSessionIntent:
    pass


@dataclass(frozen=True, slots=True)
class ResumeSessionIntent:
    session_id: str
    interrupt_left_turn: bool = False

    def __post_init__(self) -> None:
        if not self.session_id:
            raise ValueError("A session ID is required to resume a session")


type LocalSessionIntent = NewSessionIntent | ContinueSessionIntent | ResumeSessionIntent


@dataclass(frozen=True, slots=True)
class ClientDescriptor:
    info: ClientInfo
    capabilities: ClientCapabilities = field(default_factory=ClientCapabilities)


def _no_environment() -> SessionEnvironment | None:
    return None


def _default_client() -> ClientDescriptor:
    return ClientDescriptor(info=ClientInfo(name="vibe_client", version=__version__))


@dataclass(frozen=True, slots=True)
class LocalHarnessOptions:
    client: ClientDescriptor = field(default_factory=_default_client)
    session_options: SessionOptions = field(
        default_factory=lambda: SessionOptions(cwd=str(fallback_cwd().resolve()))
    )
    session: LocalSessionIntent = field(default_factory=NewSessionIntent)
    client_tool_handler: ClientToolHandler | None = None

    # Runs the workspace tools in this sandbox instead of on the host, and
    # reads the workspace context through it. Requires the Unified Harness.
    sandbox: SandboxAdapter | None = field(default=None, kw_only=True)
    # Tools the embedding host runs itself, offered to every session next to
    # Vibe's own. Internal: nothing on the wire declares them. Requires the
    # Unified Harness.
    client_tools: ClientTools | None = field(default=None, kw_only=True)
    # The user config to read in place of the user config file, as the parsed
    # TOML document. Saves to it stay in memory. Internal: an embedding host
    # serving many runs gives each its own.
    user_config: Mapping[str, Any] | None = field(default=None, kw_only=True)
    # Project instructions the embedding host gives every session, shown to
    # the model ahead of the project's AGENTS.md docs. Requires the Unified
    # Harness.
    project_instructions: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class _SessionConfig:
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema]
    harness_files: HarnessFilesManager
    org_config: OrgConfigAttempt
    org_config_key: OrgConfigKey | None
    org_config_changed_session_logging: bool = False
    config_inputs: Hashable | None = None


# The harness always binds a session to a concrete on-disk store: there is no
# in-memory backend, and a ``None`` root silently falls back to the configured save
# dir. One root per process, because ``configure_storage`` refuses to move the root
# while a session is bound to it. Every app-server on the process holds a lease, so
# the last one out removes the tree: a stop is not the end of the process, and ACP
# keeps opening sessions on it. A later session gets a fresh root, which
# ``configure_storage`` accepts because nothing is bound by then.
class ThrowawayStorageRoot:
    PREFIX = "vibe-session-logging-disabled-"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: Path | None = None
        self._leases: set[ThrowawayStorageLease] = set()

    @property
    def current(self) -> Path | None:
        with self._lock:
            return self._path

    def lease(self) -> ThrowawayStorageLease:
        lease = ThrowawayStorageLease(self)
        with self._lock:
            self._leases.add(lease)
        return lease

    def path(self) -> Path:
        with self._lock:
            if self._path is None:
                try:
                    self._path = Path(tempfile.mkdtemp(prefix=self.PREFIX))
                except OSError as exc:
                    raise RuntimeError(
                        "session_logging.enabled is false and no temporary "
                        "directory is available to hold the session store"
                    ) from exc
                logger.debug("Throwaway session store created at %s", self._path)
            return self._path

    def release(self, lease: ThrowawayStorageLease) -> None:
        with self._lock:
            # Dropping a lease rather than counting down, because the same lease
            # is released twice: `session/stop` closes the root, and a disconnect
            # closes it again, the first never having marked the app server shut
            # down. Idempotent here by construction, not by a flag the callers
            # race on from worker threads.
            self._leases.discard(lease)
            if self._leases:
                return
            path, self._path = self._path, None
        self._remove(path)

    def discard(self) -> None:
        with self._lock:
            self._leases.clear()
            path, self._path = self._path, None
        self._remove(path)

    def _remove(self, path: Path | None) -> None:
        if path is None:
            return
        try:
            shutil.rmtree(path, onexc=_reopen_and_retry)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.warning(
                "Failed to remove the throwaway session store at %s", path, exc_info=exc
            )


class ThrowawayStorageLease:
    def __init__(self, root: ThrowawayStorageRoot) -> None:
        self._root = root

    def release(self) -> None:
        self._root.release(self)


def _reopen_and_retry(
    func: Callable[[str], None], path: str, exc: BaseException
) -> None:
    # The Harness checks plugin packages out as read-only trees under the same
    # storage root the sessions live in, and nothing can be unlinked from one until
    # its directory is writable again.
    if not isinstance(exc, PermissionError):
        raise exc
    parent = Path(path).parent
    parent.chmod(parent.stat().st_mode | stat.S_IRWXU)
    func(path)


@dataclass(frozen=True, slots=True)
class HarnessServer:
    _server: AppServer
    _transport: JsonRpcTransport
    _reconnectable: bool = False

    async def serve(self) -> None:
        await self._server.serve_connection(
            self._transport, close_on_disconnect=not self._reconnectable
        )

    async def close(self) -> None:
        await self._server.close()

    async def wake_due_scheduled_loop(self) -> LoopWakeResult:
        return await self._server.wake_due_scheduled_loop()

    def connect_client(self) -> AppServerClient:
        if not self._reconnectable:
            raise RuntimeError("This app-server transport cannot reconnect")
        client_transport, server_transport = memory_transport_pair()
        return AppServerClient(
            client_transport,
            run_peer=lambda: self._server.serve_connection(
                server_transport, close_on_disconnect=False
            ),
        )


def client_tool_groups_for(
    groups: Sequence[RustToolGroupDefinition],
    plugin_names: frozenset[str],
    bound: SessionPlugins,
) -> list[RustToolGroupDefinition]:
    """The client tool groups a session may call: its BUILTIN plugins that the
    client declared at ``initialize``.
    """
    return [
        group
        for group in groups
        if group.name in bound_client_plugin_names(bound, plugin_names)
    ]


def bound_client_plugin_names(
    bound: SessionPlugins, plugin_names: frozenset[str]
) -> frozenset[str]:
    """The names of a session's BUILTIN plugins the client declared at
    ``initialize``.
    """
    return frozenset(
        plugin.name
        for plugin in bound.materialized.resolution.plugins
        if plugin.scope == SkillScope.BUILTIN and plugin.name in plugin_names
    )


@dataclass
class _BoundSession:
    """A session's plugin set plus the event a release or re-pin sets to revoke
    its in-flight client tool calls.
    """

    plugins: SessionPlugins
    revoked: asyncio.Event = field(default_factory=asyncio.Event)


class BoundSessionClientToolRunner:
    """Delegates to the connection runner only when the caller's session still
    runs the tool's plugin; a release or re-pin cancels in-flight calls.
    """

    def __init__(
        self, bound: dict[str, _BoundSession], runner: ClientToolRunner
    ) -> None:
        self._bound = bound
        self._runner = runner

    async def call_tool(self, call: ClientToolCall) -> ClientToolResult:
        caller = call.caller
        namespace = call.name.partition(".")[0]
        # A target Session's subagent binds no plugins of its own: it calls
        # its root's, as its permissions resolve.
        entry = (
            self._bound.get(caller.session_id)
            or self._bound.get(caller.root_session_id)
            if caller is not None
            else None
        )
        if (
            entry is None
            or entry.revoked.is_set()
            or not any(
                plugin.name == namespace and plugin.scope == SkillScope.BUILTIN
                for plugin in entry.plugins.materialized.resolution.plugins
            )
        ):
            return ClientToolResult(
                error=ClientToolError(
                    "The client tool caller is unavailable", "client_tool_unavailable"
                )
            )
        task = asyncio.create_task(self._runner.call_tool(call))
        revoked = asyncio.create_task(entry.revoked.wait())
        try:
            done, _pending = await asyncio.wait(
                (task, revoked), return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                return await task
            return ClientToolResult(
                error=ClientToolError(
                    "The client tool caller is unavailable", "client_tool_unavailable"
                )
            )
        finally:
            task.cancel()
            revoked.cancel()
            await asyncio.gather(task, revoked, return_exceptions=True)

    async def resolve_permission(
        self, name: str, input_value: JsonValue, caller: ClientToolCaller | None
    ) -> ClientToolPermissionContext:
        resolve_fn = getattr(self._runner, "resolve_permission", None)
        if not callable(resolve_fn) or caller is None:
            return ClientToolPermissionContext()
        namespace = name.partition(".")[0]
        entry = self._bound.get(caller.session_id) or self._bound.get(
            caller.root_session_id
        )
        if (
            entry is None
            or entry.revoked.is_set()
            or not any(
                plugin.name == namespace and plugin.scope == SkillScope.BUILTIN
                for plugin in entry.plugins.materialized.resolution.plugins
            )
        ):
            return ClientToolPermissionContext()
        resolver = cast(ClientToolPermissionResolver, resolve_fn)

        async def _run() -> ClientToolPermissionContext:
            return await resolver(name, input_value, caller)

        task = asyncio.create_task(_run())
        revoked = asyncio.create_task(entry.revoked.wait())
        try:
            done, _pending = await asyncio.wait(
                (task, revoked), return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                return await task
            return ClientToolPermissionContext()
        finally:
            task.cancel()
            revoked.cancel()
            await asyncio.gather(task, revoked, return_exceptions=True)


class _LazyGenAISpanSink:
    _record: Callable[[LocalGenAISpanEvent], None] | None = None

    def __init__(self, otel: ProcessOtel, cfg: Callable[[], VibeConfigSchema]) -> None:
        self._otel, self._cfg = otel, cfg

    @property
    def enabled(self) -> bool:
        if self._otel.enabled:
            return True
        if is_external_monitoring_disabled():
            return False
        cfg = self._cfg()
        return cfg.enable_telemetry and cfg.enable_otel

    def __call__(self, event: LocalGenAISpanEvent) -> None:
        if not self.enabled or (not self._otel.enabled and not self._otel.configured):
            return
        if self._record is None:
            from vibe.app_server._local_genai_spans import LocalGenAISpans

            self._record = LocalGenAISpans(self._otel, self._cfg).record
        self._record(event)


def _packaged_builtin_plugin_roots() -> list[Path]:
    """Discover built-in plugin directories without importing ``_plugins``."""
    try:
        import vibe.plugins.builtins as builtins_pkg
    except ImportError:
        return []
    return [Path(builtins_pkg.__file__).parent]


class HarnessProcess:
    def __init__(  # noqa: PLR0913 - one collaborator per concern, all keyword-only
        self,
        harness_files: HarnessFilesManager | None = None,
        *,
        services: ProcessServices,
        additional_builtin_plugin_roots: Sequence[Path] = (),
        shared: bool = False,
        sandbox: SandboxAdapter | None = None,
        client_tools: ClientTools | None = None,
        user_config: Mapping[str, Any] | None = None,
        project_instructions: str | None = None,
        agent_socket: AgentSocketMount | None = None,
        credentials: Mapping[str, str] | None = None,
        process_settings: ProcessSettings | None = None,
    ) -> None:
        from vibe.app_server.mcp_catalog import MCPCatalogService
        from vibe.app_server.plugin_catalog import PluginCatalogService

        # Shared with every other channel of the OS process, which owns them.
        self.services = services
        # The agent server's sandbox, tools and instructions, when the
        # handshake succeeded; otherwise every session open reports its failure.
        self._agent_socket = agent_socket
        # A run's own API keys, by environment variable name: they resolve
        # before this process's, for its model calls only.
        self._credentials = credentials
        # What this process applies to every run, which a session's config
        # must agree with.
        self._process_settings = process_settings
        if agent_socket is not None and agent_socket.agent_socket is not None:
            sandbox = agent_socket.agent_socket.sandbox
            client_tools = agent_socket.agent_socket.client_tools()
            project_instructions = agent_socket.agent_socket.instructions
        if (
            sandbox is not None
            and harness_files is not None
            and "project" in harness_files.sources
        ):
            # The project lives in the sandbox; its config, skills and hooks
            # would be read from the host's disk at the same path.
            raise HeadlessUsageError("A sandboxed session cannot load project files")
        # The connection's credential selection, bound by create_harness_server.
        self.credentials = ConnectionCredentials()
        # Connection-scoped API-key/CLI-OIDC policy bound by create_harness_server
        # so runtime callbacks running outside a request's ContextVar keep the
        # connection's isolation (Desktop, host-auth, and API-key-bound CLI).
        self._api_key_policy_factory: (
            Callable[[], AbstractContextManager[None]] | None
        ) = None
        self._principal_scope_provider: Callable[[], str] = lambda: ""
        # The environment the connection's client sent, bound with the policy.
        self._connection_environment = _no_environment
        self.imports = build_local_imports_service(
            self.build_import_writer, self.build_import_local_projects
        )
        self.harness_files = harness_files or HarnessFilesManager(
            sources=("user",) if sandbox is not None else ("user", "project")
        )
        if user_config is not None:
            self.harness_files = replace(self.harness_files, user_config=user_config)
        self._sandbox = sandbox
        # The tool helper's crashes in a row in the sandbox, counted across
        # this process's sessions, as they share the sandbox. Made with the
        # first unified session.
        self._helper_crashes: HelperCrashCount | None = None
        # The skills copied into the sandbox, shared by this process's sessions.
        self._sandbox_skills: SandboxSkills | None = None
        if sandbox is not None:
            from vibe.app_server._sandbox_skills import SandboxSkills

            self._sandbox_skills = SandboxSkills(sandbox)
        # First: tools Vibe cannot offer fail the process before any session.
        self._client_tools = ClientToolExecutor(client_tools)
        # The template advertises socket-declared groups host-wide; groups a
        # client declares at ``initialize`` ride on their plugin capabilities.
        self._template_client_tool_groups = self._client_tools.groups
        # The plugins a client declared at ``initialize`` whose tools this
        # process serves, and the plugin set each bound session runs.
        self._client_plugin_names: frozenset[str] = frozenset()
        self._bound_session_plugins: dict[str, _BoundSession] = {}
        self._client_hooks: ClientHooks | None = None
        self._project_instructions = project_instructions
        self._close_lock = asyncio.Lock()
        self._closed = False
        self._shared = shared
        self._experimental_harness_host: object | None = None
        self._throwaway_storage_root = ThrowawayStorageRoot()
        self._builtin_plugin_roots = [
            *_packaged_builtin_plugin_roots(),
            *additional_builtin_plugin_roots,
        ]
        # The session_start context each session owes its next message, shared by
        # every session of this process: a Host-global builtin pre_agent hook
        # hands it over.
        self.session_start_contexts = SessionStartContexts()
        self.mcp_authentication = services.mcp_authentication
        self.mcp_catalog = MCPCatalogService(
            self.mcp_authentication,
            sessionless_catalog_factory=self.build_sessionless_mcp_catalog,
            principal_scope=self.principal_scope,
        )
        self.connector_catalog = ConnectorCatalogService(
            services.connector_catalog,
            implicit_source_enabled=True,
            sessionless_catalog_factory=self.build_sessionless_mcp_catalog,
            credentials=self.credentials,
        )
        self.host_handler = HostRequestHandler(
            self.harness_files,
            org_config=services.org_config,
            credentials=self.credentials,
            worktrees=services.worktrees,
            experiments=services.experiments,
            model_catalog=services.model_catalog,
            session_configs=services.session_configs,
            image_fallback=True,
            builtin_plugin_roots=self._builtin_plugin_roots,
            open_sessions=services.open_sessions,
            config_changes=services.config_changes,
            connector_catalog=self.connector_catalog.read_cached_catalog,
            workspace_assets=services.workspace_assets,
        )
        self.plugin_catalog = PluginCatalogService()
        self._connector_warm_up: asyncio.Task[None] | None = None

    def _local_harness_host(self) -> Any:
        if self._experimental_harness_host is None:
            candidate = create_experimental_harness_host(
                http_transport_pool=self.services.http_pool.local
            )
            # The Host-global builtin hook registry: the lazy AGENTS.md
            # injection handler must not land in any session's *foreign*
            # handler map, or it surfaces public hook-run notices. The
            # matching binding is merged into every session's compiled
            # hooks at context build (see merge_agents_md_hook).
            from vibe.app_server._agents_md_hooks import agents_md_hook_handlers

            try:
                builtin_hooks = agents_md_hook_handlers(self.harness_files)
                cast(Any, candidate).configure_hook_handlers(
                    replace(
                        builtin_hooks,
                        pre_agent_turn={
                            **builtin_hooks.pre_agent_turn,
                            SESSION_START_CONTEXT_BINDING_ID: session_start_context_handler(
                                self.session_start_contexts
                            ),
                        },
                    )
                )
            except Exception as exc:
                raise runtime_startup_error(
                    f"the runtime host rejected its configuration: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            self._experimental_harness_host = candidate
        return self._experimental_harness_host

    def configure_agent_plugins(
        self,
        plugins: list[AgentPlugin],
        definitions: list[ClientToolDefinitionParams],
        runner: ClientToolRunner,
    ) -> None:
        if plugins and self._shared:
            raise ValueError("Client tools require a dedicated client session host")
        if not plugins and not definitions:
            return
        roots = {plugin.name: Path(plugin.root).resolve() for plugin in plugins}
        if len(roots) != len(plugins) or len(set(roots.values())) != len(roots):
            raise ValueError("Client plugins require distinct names and roots")
        if any(tool.namespace not in roots for tool in definitions):
            raise ValueError("Client tools require a declared Agent Plugin")
        if self._client_plugin_names or self._client_tools.group_names:
            raise ValueError("Client tools cannot change while sessions are active")
        bound_runner = BoundSessionClientToolRunner(self._bound_session_plugins, runner)
        self._client_plugin_names = frozenset(roots)
        self._client_tools = ClientToolExecutor(
            ClientTools(
                definitions=[
                    ClientToolDefinition(
                        namespace=tool.namespace,
                        name=tool.name,
                        description=tool.description,
                        input_schema=tool.input_schema,
                        output_schema=tool.output_schema,
                        default_permission=tool.default_permission,
                        permission_scope=tool.permission_scope,
                        permission_group=tool.permission_group,
                    )
                    for tool in definitions
                ],
                runner=bound_runner,
                resolve_permission=bound_runner.resolve_permission,
            )
        )

    def configure_client_hooks(
        self,
        definitions: Sequence[ClientHookDefinitionParams],
        runner: ClientHookRunner,
    ) -> None:
        if definitions and self._shared:
            raise ValueError("Client hooks require a dedicated client session host")
        if definitions and client_hooks_disabled():
            raise ValueError(
                f"Client hooks are disabled by {DISABLE_CLIENT_HOOKS_ENV_VAR}"
            )
        if not definitions:
            self._client_hooks = None
            return
        if self._client_hooks is not None or self._bound_session_plugins:
            raise ValueError("Client hooks cannot change while sessions are active")
        self._client_hooks = compile_client_hooks(definitions, runner)

    def _client_tool_groups(
        self, bound: SessionPlugins
    ) -> list[RustToolGroupDefinition]:
        return client_tool_groups_for(
            self._client_tools.groups, self._client_plugin_names, bound
        )

    async def _remember_bound_plugins(
        self, session_id: str, bound: SessionPlugins
    ) -> None:
        existing = self._bound_session_plugins.get(session_id)
        if existing is not None:
            same = bound_client_plugin_names(
                existing.plugins, self._client_plugin_names
            ) == bound_client_plugin_names(bound, self._client_plugin_names)
            if same:
                existing.plugins = bound
                return
            existing.revoked.set()
        self._bound_session_plugins[session_id] = _BoundSession(bound)

    async def _forget_bound_plugins(self, session_id: str) -> None:
        entry = self._bound_session_plugins.pop(session_id, None)
        if entry is not None:
            entry.revoked.set()

    def bind_api_key_policy(
        self,
        factory: Callable[[], AbstractContextManager[None]],
        *,
        environment: Callable[[], SessionEnvironment | None] = _no_environment,
    ) -> None:
        self._api_key_policy_factory = factory
        self._connection_environment = environment

    def bind_principal_scope(self, provider: Callable[[], str]) -> None:
        self._principal_scope_provider = provider

    def principal_scope(self) -> str:
        return self._principal_scope_provider()

    def _session_api_key_policy(
        self, entrypoint: AgentEntrypoint
    ) -> AbstractContextManager[None]:
        if _is_desktop_session(entrypoint):
            # The VS Code extension's app-server spawns with
            # ``VIBE_EXTENSION_KEY_FALLBACK`` and authenticates with its own
            # persisted API key, so its sessions keep both gates open — same
            # exception as the connection policy.
            if _uses_extension_oidc(MISTRAL_API_KEY_ENV):
                return connection_api_key_policy(
                    allow_cli_oidc=True,
                    allow_ambient_mistral_api_key=True,
                    environment=self._connection_environment(),
                )
            return _desktop_api_key_policy(self._connection_environment())
        if self._api_key_policy_factory is not None:
            return self._api_key_policy_factory()
        return nullcontext()

    def _session_base_env(
        self, entrypoint: AgentEntrypoint, environment: SessionEnvironment | None
    ) -> Callable[[], Mapping[str, str]]:
        """What a session's commands and hooks start from, read at each start.

        A Desktop session with no client environment reads it under the
        Desktop policy, so it never gets setup's ``MISTRAL_API_KEY`` even when
        it runs with no connection policy in effect.
        """
        if environment is not None or not _is_desktop_session(entrypoint):
            return base_environ_for(environment)
        return _desktop_child_environ

    def start_connector_warm_up(self) -> None:
        """Fetch the connector catalog now, before any session needs it.

        A session's first turn waits for the catalog when nothing is cached,
        and every session joins this fetch rather than starting its own. It
        fetches whatever the age of the copy on disk: a connector connected
        while no app server ran reaches every session at its next turn
        boundary.

        Only the stdio servers start it; the process is left to end with them.
        """
        if self._connector_warm_up is None and not self._closed:
            self._connector_warm_up = asyncio.create_task(
                self._warm_connector_catalog(), name="vibe-connector-warm-up"
            )

    async def _warm_connector_catalog(self) -> None:
        try:
            orchestrator = await self.build_sessionless_mcp_catalog()
            await self.connector_catalog.warm_up(orchestrator)
        except Exception as exc:
            logger.info("Connector catalog warm-up failed: %s", exc)

    def create_session_backend_host(
        self, services: SessionBackendServices
    ) -> SessionBackendHost:
        from vibe.app_server._unified_harness_backend_adapter import adapt_harness_host

        if self._agent_socket is not None:
            self._agent_socket.subscribe(services.notify)
        # One per app server, even in a shared process: closing one app server
        # waits for its own background hooks only, and leaves the others running.
        host_hooks = HostHooks()
        process = self

        class _BuildSessionContext:
            async def build_for_runtime(
                self,
                options: SessionOptions,
                *,
                require_api_key: bool = True,
                entrypoint: AgentEntrypoint = "cli",
                org_config: OrgConfigSource,
                runtime_type: RuntimeType | None = None,
                session_id: str | None = None,
            ) -> UnifiedSessionContext:
                context = await process.build_unified_session_context(
                    options,
                    require_api_key=require_api_key,
                    entrypoint=entrypoint,
                    org_config=org_config,
                    runtime_type=runtime_type,
                    session_id=session_id,
                    session_spawner=session_spawner_for(services),
                    session_peers=session_peers_for(services),
                    reply_route=services,
                    agent_worktrees=services.client_capabilities().agent_worktrees,
                    agent_projects=services.client_capabilities().agent_projects,
                    supported_plugin_parts=services.client_capabilities().supported_plugin_parts(),
                    launch_context=_build_launch_context_from_services(services),
                    todo_plan=services.client_capabilities().todo_plan,
                )
                return replace(context, host_hooks=host_hooks)

        return adapt_harness_host(
            None,
            _BuildSessionContext(),
            services,
            host_factory=self._local_harness_host,
            target_runtimes=self.services.target_runtimes,
            host_hooks=host_hooks,
            pin_session_options=None
            if self._agent_socket is None
            else self._agent_socket.pin_session_options,
            worktree_housekeeping=self.services.worktrees,
            subscription_index_rebuild=self.services.subscription_index_rebuild,
            worktree_naming_credentials=self.utility_credentials,
            open_sessions=self.services.open_sessions,
            session_leases=self.services.session_leases,
            listed_rows=self.services.listed_rows,
            build_read_context=self.build_unified_read_context,
            build_resume_bootstrap=self.build_unified_resume_bootstrap,
            session_hosts=self.services.session_hosts,
            http_pool=self.services.http_pool,
            launch_context_getter=lambda: _build_launch_context_from_services(services),
            # Neither the TUI nor ``vibe -p`` reaches ``HarnessProcess.close``
            # on the way out; both stop at the host's shutdown. A store hung
            # off ``close`` alone would survive every interactive run. A
            # shared process outlives each app server: only ``close`` may shut
            # its Host down and discard the store the Host still writes into.
            release_storage=(
                None if self._shared else self._throwaway_storage_root.lease().release
            ),
            owns_host=not self._shared,
        )

    def utility_credentials(
        self, orchestrator: ConfigOrchestrator[VibeConfigSchema]
    ) -> UtilityCredentials:
        """The connection's credentials for a utility call made with a config
        of its own (worktree naming, which loads the config of the directory
        it names in).

        Its credential services live as long as that config: one naming call.
        The connection's sign-in still learns of a refusal, so the next call
        sends a replacement rather than the refused token.
        """
        endpoints = sign_in_endpoints(self.credentials)
        return UtilityCredentials(
            platform=self.credentials,
            for_provider=lambda name: self._provider_credentials(orchestrator, name),
            run_keys=self._credentials,
            prepare_config=(
                None
                if endpoints is None
                else lambda target: apply_sign_in_endpoints(target, endpoints)
            ),
        )

    def _provider_credentials(
        self,
        orchestrator: ConfigOrchestrator[VibeConfigSchema],
        provider_name: str,
        *,
        environment: SessionEnvironment | None = None,
    ) -> ProviderCredentialService:
        """What a call to the provider named ``provider_name`` sends, pinned to
        that provider so a key always matches its route's endpoint.

        ``environment`` is the session's; by default, the one in effect here.
        """
        from vibe.app_server._provider_credentials import ProviderCredentialService

        return ProviderCredentialService(
            orchestrator,
            select_provider=_named_provider(provider_name),
            credentials=self._credentials,
            platform_credentials=self.credentials,
            environment=environment,
        )

    async def close(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
        if (warm_up := self._connector_warm_up) is not None:
            warm_up.cancel()
            # Not ``suppress``: a cancellation of ``close`` itself must still land.
            await asyncio.wait([warm_up])
        errors: list[BaseException] = []
        try:
            await self.imports.close()
        except BaseException as exc:
            errors.append(exc)
        if self._experimental_harness_host is not None:
            try:
                await cast(Any, self._experimental_harness_host).shutdown()
            except BaseException as exc:
                errors.append(exc)
        await asyncio.to_thread(self._throwaway_storage_root.discard)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Failed to close the harness process", errors)

    def _unified_storage_root(self, session_logging: SessionLoggingConfig) -> str:
        if session_logging.enabled:
            save_dir = Path(session_logging.save_dir)
            # Storage usage counts every store open here, not only the default.
            self.services.storage_usage.add_session_root(save_dir)
            self.services.worktrees.add_session_root(save_dir)
            return session_logging.save_dir
        return str(self._throwaway_storage_root.path())

    async def build_sessionless_mcp_catalog(
        self,
    ) -> ConfigOrchestrator[VibeConfigSchema]:
        session_config = await self._build_session_config(SessionOptions())
        return session_config.config_orchestrator

    def new_local_mcp_tools(
        self, client_info: Callable[[], ClientInfo]
    ) -> LocalMCPTools:
        """The user's local MCP tools for one connection, without a session:
        the user's own config and local plugins, on this process's shared
        stdio pool. Client information is read after the connection initializes.
        """
        from vibe.app_server._local_mcp_tools import LocalMCPDependencies, LocalMCPTools

        services = self.services

        async def plugin_servers(
            orchestrator: ConfigOrchestrator[VibeConfigSchema],
        ) -> Sequence[PluginMCPServerDefinition]:
            from vibe.app_server._plugins import (
                resolve_plugin_mcp_servers,
                session_builtin_plugin_roots,
            )

            return await resolve_plugin_mcp_servers(
                self.host_handler.user_config_files(),
                config_orchestrator=orchestrator,
                builtin_plugin_roots=session_builtin_plugin_roots(
                    self._builtin_plugin_roots,
                    minimal_harness_prompt=(
                        orchestrator.config.experimental_minimal_harness_prompt
                    ),
                ),
                credentials=self.credentials,
                workspace_assets=services.workspace_assets,
            )

        def desktop_identity() -> MCPClientInfo | None:
            hello = client_info()
            return desktop_mcp_client_info(
                hello.entrypoint, name=hello.name, version=hello.version
            )

        def user_agent() -> str:
            hello = client_info()
            return mcp_user_agent(hello.entrypoint, desktop_version=hello.version)

        def new_plugin_catalog(config: VibeConfigSchema) -> PluginMCPCatalog:
            return self._build_plugin_mcp_catalog(
                config, user_agent=user_agent(), client_info=desktop_identity()
            )

        return LocalMCPTools(
            LocalMCPDependencies(
                read_config=self.host_handler.user_config_orchestrator,
                plugin_servers=plugin_servers,
                new_plugin_catalog=new_plugin_catalog,
                catalog=self.mcp_catalog,
                authentication=self.mcp_authentication,
                principal_scope=self.principal_scope,
                user_agent=user_agent,
                client_info=desktop_identity,
                stdio_pool=services.mcp_stdio_pool,
                discovery=services.mcp_discovery,
                http_pool=services.http_pool,
            )
        )

    async def build_import_writer(self) -> UnifiedSessionImportWriter:
        from vibe.app_server._unified_import_writer import UnifiedSessionImportWriter

        session_config = await self._build_session_config(SessionOptions())
        config = session_config.config_orchestrator.config
        return UnifiedSessionImportWriter(config.session_logging)

    async def build_import_local_projects(self) -> LocalProjectStore:
        from vibe.app_server._local_projects import LocalProjectStore

        return LocalProjectStore()

    def _read_context_from_session_config(
        self,
        options: SessionOptions,
        session_config: _SessionConfig,
        *,
        org_config_changed_session_logging: bool = False,
        org_config_report: OrgConfigReport | None = None,
    ) -> UnifiedReadContext:
        from vibe.app_server._unified_harness_backend_adapter import UnifiedReadContext

        config_orchestrator = session_config.config_orchestrator
        legacy_store = LegacySessionStore(config_orchestrator.config)

        def build_agents() -> AgentManager:
            return AgentManager(
                config_orchestrator,
                options.agent,
                harness_files=session_config.harness_files,
                initial_policy=options.approval_policy,
                agent_cache=self.services.workspace_assets,
            )

        return UnifiedReadContext(
            storage_root=self._unified_storage_root(
                config_orchestrator.config.session_logging
            ),
            config_orchestrator=config_orchestrator,
            harness_files=session_config.harness_files,
            legacy_source_loader=legacy_store.loader(),
            legacy_source_resolver=legacy_store.resolver(),
            build_agents=build_agents,
            org_config_changed_session_logging=org_config_changed_session_logging,
            org_config_report=org_config_report,
        )

    async def build_unified_read_context(
        self, options: SessionOptions
    ) -> UnifiedReadContext:
        """Deliberately not ``build_unified_session_context``: a read resolves no
        model, tool, plugin, MCP server or connector.
        """
        session_config = await self._build_session_config(options)
        return self._read_context_from_session_config(options, session_config)

    async def build_unified_resume_bootstrap(
        self, options: SessionOptions
    ) -> UnifiedReadContext:
        source = OrgConfigSource.ENSURED
        first: OrgConfigAttempt | None = None
        while True:
            session_config = await self._build_session_config(
                options, org_config=source, check_process_settings=False
            )
            first = first or session_config.org_config
            try:
                if self._process_settings is not None:
                    self._process_settings.check(
                        session_config.config_orchestrator.config
                    )
                break
            except Exception:
                retry = session_config.org_config.next_source()
                if retry is None:
                    raise
                source = retry
        fetch_outcome = first.fetch_outcome
        report = (
            OrgConfigReport(fetch_outcome=fetch_outcome)
            if fetch_outcome is not None
            else None
        )
        return self._read_context_from_session_config(
            options,
            session_config,
            org_config_changed_session_logging=session_config.org_config_changed_session_logging,
            org_config_report=report,
        )

    async def build_unified_session_context(  # noqa: PLR0913 - composition root options
        self,
        options: SessionOptions,
        *,
        require_api_key: bool = True,
        entrypoint: AgentEntrypoint = "cli",
        org_config: OrgConfigSource = OrgConfigSource.CACHED,
        runtime_type: RuntimeType | None = None,
        session_id: str | None = None,
        session_spawner: SessionSpawner | None = None,
        session_peers: SessionPeers | None = None,
        reply_route: SessionPeers | None = None,
        agent_worktrees: bool = False,
        agent_projects: bool = False,
        supported_plugin_parts: frozenset[UnsupportedPart] = frozenset(),
        launch_context: LaunchContext | None = None,
        todo_plan: bool = False,
    ) -> UnifiedSessionContext:
        """Build a session context; no build fails because of the org config.

        ``org_config`` is ``ENSURED`` for a session start: it waits for a first
        copy when the process holds none. Every other build uses the copy the
        process holds. When the session cannot be built or run under it, the
        build falls back to local config, on the runtime the org config
        selected. A failure with no
        org config applied is the local config's, and propagates. Nothing is
        removed from the cache: the failure can be this project's or this
        user's local config, not the org config's. The context carries the
        report for the session to publish.
        """
        with self._session_api_key_policy(entrypoint):
            source = org_config
            error: Exception | None = None
            first: OrgConfigAttempt | None = None
            while True:
                session_config = await self._build_session_config(
                    options, org_config=source, check_process_settings=False
                )
                applied = session_config.org_config
                first = first or applied
                effective_runtime = runtime_type
                if effective_runtime is None:
                    if isinstance(session_config, _SessionConfig) and isinstance(
                        session_config.config_orchestrator.config, VibeConfigSchema
                    ):
                        config = session_config.config_orchestrator.config
                        if session_id is not None and config.session_logging.enabled:
                            storage_root = self._unified_storage_root(
                                config.session_logging
                            )
                            effective_runtime = await stored_runtime_type(
                                unified_session_dir(storage_root, session_id)
                            )
                        else:
                            effective_runtime = (
                                "target"
                                if config.experimental_target_runtime
                                else "local"
                            )
                    else:
                        effective_runtime = "local"
                try:
                    if self._process_settings is not None:
                        self._process_settings.check(
                            session_config.config_orchestrator.config
                        )
                    # A keyring read the loop left to a thread is awaited:
                    # a cold cache never fails the start for a missing key.
                    missing_key = (
                        await after_keyring_reads(
                            partial(
                                _check_active_provider_key,
                                session_config.config_orchestrator,
                                self.credentials,
                                self._credentials,
                                entrypoint,
                            )
                        )
                        if require_api_key
                        else None
                    )
                    context = await self._build_unified_session_context_once(
                        options,
                        session_config,
                        entrypoint=entrypoint,
                        runtime_type=effective_runtime,
                        session_spawner=session_spawner,
                        session_peers=session_peers,
                        reply_route=reply_route,
                        agent_worktrees=agent_worktrees,
                        agent_projects=agent_projects,
                        supported_plugin_parts=supported_plugin_parts,
                        launch_context=launch_context,
                        todo_plan=todo_plan,
                    )
                    await _accept_org_config(context)
                    break
                except Exception as exc:
                    # A context the Core check rejected is dropped without being
                    # closed: nothing in it is open yet. Its experiment client
                    # connects on the first evaluation, after the session opens,
                    # and the MCP auth service holds its bindings by weak reference.
                    retry = applied.next_source()
                    if retry is None:
                        raise
                    error = error or exc
                    source = retry
                    if session_id is None:
                        # A new session keeps the runtime the org config
                        # selected: the fallback drops the org config, not that
                        # choice. A saved one reads its own again.
                        runtime_type = effective_runtime
        outcome = fetch_outcome = first.fetch_outcome
        if error is not None:
            logger.warning("Org config rejected by the session", exc_info=error)
            outcome = AdminConfigApplyResult(
                AdminConfigOutcome.APPLY_FAILED, error=str(error)
            )
        elif (cache_failure := applied.cache_failure) is not None:
            outcome = cache_failure
        context.org_config_report.report = OrgConfigReport(
            outcome,
            excluded_agent=context.agents.excluded_agent,
            fetch_outcome=fetch_outcome,
            missing_key=missing_key,
        )
        # What the follower compares a refresh against: a copy this build
        # could not run under is not news to apply again.
        context.org_config_report.loaded = first.considered or ""
        return context

    async def _build_unified_session_context_once(  # noqa: PLR0912, PLR0913, PLR0914, PLR0915 - composition root
        self,
        options: SessionOptions,
        session_config: _SessionConfig,
        *,
        entrypoint: AgentEntrypoint,
        runtime_type: RuntimeType,
        session_spawner: SessionSpawner | None,
        session_peers: SessionPeers | None,
        reply_route: SessionPeers | None,
        agent_worktrees: bool,
        agent_projects: bool,
        supported_plugin_parts: frozenset[UnsupportedPart],
        launch_context: LaunchContext | None = None,
        todo_plan: bool,
    ) -> UnifiedSessionContext:
        capabilities = context_capabilities(runtime_type)
        from mistralai_vibe_local_harness.protocol import (
            DEFAULT_AGENT_OPERATIONS,
            RustAutomaticCompactionPolicy,
            RustBashSettings,
            RustContextSettings,
            RustDisabledOutputLimitRecovery,
            RustDisabledRuntimeToolFeature,
            RustEnabledAgentTools,
            RustEnabledModelWait,
            RustEnabledRuntimeToolFeature,
            RustFilesystemLargeOutputPolicy,
            RustGitBashCommandEnvironment,
            RustHarnessCapabilitySet,
            RustHarnessConfig,
            RustHarnessSettings,
            RustPowerShellCommandEnvironment,
            RustProgrammaticToolSettings,
            RustPromptSettings,
            RustProvidedToolDefinition,
            RustRetryOutputLimitRecovery,
            RustToolGroupDefinition,
            RustToolSettings,
            RustTurnSettings,
            RustUnixCommandEnvironment,
        )
        from mistralai_vibe_local_harness.vibe import (
            FILE_SYSTEM,
            CompletionPricing,
            HelperCrashCount,
            LocalModelRoute,
            LocalRuntimeAdapterConfig,
            OversizedResultPolicy,
            SessionWorkspace,
            SharedCompletionBudget,
            output_room,
            rust_model_facts,
            sandbox_path,
        )
        from vibe.app_server._agents_md_hooks import register_access_roots
        from vibe.app_server._completion_attribution import (
            CompletionAffinityHolder,
            CompletionAttributionHolder,
        )
        from vibe.app_server._completion_facts import (
            ModelFactsError,
            SavedCompletionFacts,
            SessionModelFacts,
            compile_session_model_facts,
            resolve_catalogue_credentials,
        )

        # Import the provider service after loading the bundled Harness package.
        from vibe.app_server._context_breakdown import ModelRequestLog
        from vibe.app_server._mcp_paths import mcp_descriptor_cache_root
        from vibe.app_server._plugins import (
            plugin_agent_names,
            plugin_agent_sources,
            plugin_issues,
            requested_plugin_definitions,
        )
        from vibe.app_server._session_backend_port import (
            ResolvedConnectorSelection,
            ResolvedMCPCatalog,
        )
        from vibe.app_server._subagent_permissions import SubagentPermissions
        from vibe.app_server._subagent_runs import SubagentSteps
        from vibe.app_server._unified_harness_backend_adapter import (
            CompletionBudgetSlot,
            CorrelationIdHolder,
            HeadlessRunConfirmation,
            MalformedToolCallsQueue,
            OrgConfigKeySlot,
            RequestSentQueue,
            UnifiedConfigCandidate,
            UnifiedRuntimeDerivation,
            UnifiedSessionContext,
            UnifiedSessionSettings,
            VibeDeclaredCompletionRoute,
            WorkspaceSlot,
        )
        from vibe.app_server._unified_permissions import (
            PermissionConfig,
            ProvidedToolNames,
            UnifiedPermissionResolver,
        )
        from vibe.app_server.smart_approve import (
            ClassifierRoute,
            ClassifierRoutes,
            SmartApproveSessions,
            SmartApproveSlot,
            local_tool_policy,
        )
        from vibe.core.tools.builtins.ask_user_question import AskUserQuestion
        from vibe.questions import UserQuestionRequest, UserQuestionResult

        # A rebuild for a live session adopts the previous context's slot
        # (``CompletionBudgetSlot.adopt``); derivations after the adopt read the
        # shared budget, so this one only serves a new run. A target Session's
        # is Vibe's own, which it takes without the local runtime.
        budget_class = (
            CompletionSpendBudget
            if runtime_type == "target"
            else SharedCompletionBudget
        )
        completion_budget = CompletionBudgetSlot(
            budget_class(
                max_total_tokens=options.max_session_tokens, max_price=options.max_price
            )
            if options.max_session_tokens is not None or options.max_price is not None
            else None
        )

        def completion_pricing(model: ModelConfig) -> CompletionPricing:
            # Every route carries its model's price, budgeted or not: a rebuild
            # whose options lack ``max_price`` (a relocation, say) may adopt a
            # priced budget. A price of 0, the default, is a free model.
            return CompletionPricing(
                input_per_million=model.input_price,
                output_per_million=model.output_price,
                cached_input_per_million=model.cached_input_price,
            )

        utility_completion_backend = utility_completion_backend_for(
            runtime_type, self.services.http_pool
        )

        config_orchestrator = session_config.config_orchestrator
        harness_files = session_config.harness_files
        config = config_orchestrator.config
        sandbox = self._sandbox
        # The environment of the client that opens the session, copied into it:
        # its commands, hooks and MCP servers start from it, and its keys are
        # read from it. ``None``: this process's own, as in a private server.
        environment = current_session_environment()
        if self._helper_crashes is None:
            self._helper_crashes = HelperCrashCount()
        helper_crashes = self._helper_crashes
        cwd = self._session_cwd(options)
        if sandbox is None:
            _prefetch_project_context(config, cwd, environment)
        # The harness reads a non-empty root set as the complete one, so the cwd
        # has to stay in it: ``--add-dir`` widens the workspace, never replaces it.
        if sandbox is None:
            workspace = SessionWorkspace(
                cwd=cwd,
                roots=(
                    cwd,
                    *(Path(root).expanduser() for root in options.workspace_roots),
                    *harness_files.access_roots,
                ),
            )
            register_access_roots(
                workspace.cwd, workspace.roots, harness_files.access_roots
            )
        else:
            # Sandbox paths: normalized, never resolved against the host.
            workspace = SessionWorkspace(
                cwd=cwd,
                roots=(
                    cwd,
                    *(sandbox_path(root, cwd=cwd) for root in options.workspace_roots),
                ),
                path_space="sandbox",
            )
        workspace_slot = WorkspaceSlot(workspace)
        # A sandbox has no host checkout to keep clean.
        agent_worktrees = agent_worktrees and sandbox is None
        # Read once: the repository the session starts in does not change,
        # and a derivation runs on every configuration change.
        may_leave_for_a_worktree = agent_worktrees and await asyncio.to_thread(
            _may_leave_for_a_worktree, cwd
        )
        # Built before the plugins, which bind the workspace's own agent types
        # through the same projection as a plugin's and therefore need a manager
        # to read them from. Both the credential service and the agent manager
        # read the orchestrator lazily, so they stay correct across every config
        # mutation and must outlive any single derivation. Off the loop: it
        # reads every agent file and rebuilds the config.
        agents = await asyncio.to_thread(
            AgentManager,
            config_orchestrator,
            options.agent,
            harness_files=harness_files,
            initial_policy=options.approval_policy,
            agent_cache=self.services.workspace_assets,
        )
        # Derivation reads the probe's answer synchronously, so it must finish
        # first. Only features on at open are probed; one turned on later falls
        # back until the next session open.
        probe_features = tuple(
            feature
            for feature, enabled in (
                (
                    UtilityFeature.SMART_APPROVE,
                    agents.active_policy.name == ApprovalPolicyName.SMART_APPROVE,
                ),
            )
            if enabled
        )

        def declared_model(
            overrides: Mapping[str, Any],
        ) -> tuple[ModelConfig, SessionModelFacts, ProviderConfig] | None:
            # Resolved as the session resolves its own model, from the profile's
            # layer over the session's config; only the alias lookup differs, as
            # a model the allowlist excludes is refused rather than replaced.
            alias = overrides.get("active_model")
            if alias is None:
                return None
            profile_config = config_orchestrator.copy()
            apply_profile_overrides(profile_config, dict(overrides))
            config = profile_config.config
            if isinstance(alias, str):
                alias = config.resolve_model_name(alias)
            model = config.models.get(alias) if isinstance(alias, str) else None
            if model is None:
                raise ValueError(
                    f"active_model: {alias!r} is not an alias defined in [[models]]"
                )
            if alias not in config.available_models():
                raise ValueError(
                    f"active_model: {alias!r} ({model.name}) is excluded by "
                    "allowed_models"
                )
            # The destination comes from the session's own providers: the session's
            # key for a provider must not follow an endpoint the profile redefined.
            provider_cfg = config_orchestrator.config.get_provider_for_model(model)
            # Compiled as the session compiles its own agent route, so the child
            # gets the same fitted thinking level, output cap and Core facts.
            try:
                with self._session_api_key_policy(entrypoint):
                    facts = compile_session_model_facts(
                        provider_cfg,
                        model,
                        model,
                        credentials=self.credentials,
                        refused=saved_completion_facts.refused_image_limit,
                    )
            except ModelFactsError as error:
                raise ValueError(
                    f"active_model: {alias!r} ({model.name}): {error}"
                ) from error
            return model, facts, provider_cfg

        def child_model(overrides: Mapping[str, Any]) -> PublicChildModel | None:
            try:
                declared = declared_model(overrides)
            except ValueError:
                return None
            if declared is None:
                return None
            model, facts, _ = declared
            return PublicChildModel(
                display_name=model.display_name or model.alias,
                thinking=facts.agent_thinking,
            )

        def completion_route(
            overrides: Mapping[str, Any],
        ) -> DeclaredCompletionRoute | None:
            declared = declared_model(overrides)
            if declared is None:
                return None
            model, facts, provider_cfg = declared
            session = config_orchestrator.config
            return VibeDeclaredCompletionRoute(
                model=LocalModelRoute(
                    model=model.name,
                    instruction_bundle=facts.agent_instruction_bundle,
                    temperature=model.temperature,
                    thinking=facts.agent_thinking,
                    top_p=model.top_p,
                    max_output_tokens=facts.agent.max_output_tokens,
                    output_room=output_room(
                        facts.agent.context_window, facts.agent.compaction_threshold
                    ),
                    reasoning=facts.agent_reasoning,
                    picks_own_sampling=facts.agent_picks_own_sampling,
                    signed_thinking_blocks=facts.agent_signed_thinking_blocks,
                    pricing=completion_pricing(model),
                ),
                provider=_utility_provider_route(
                    provider_cfg,
                    session_provider_name=session.get_provider_for_model(
                        session.get_active_model()
                    ).name,
                    credentials=credentials_for(provider_cfg.name),
                    enabled=True,
                ),
                model_facts=rust_model_facts(facts.agent),
                max_images=model.max_images,
            )

        # A sandbox is a POSIX environment whatever the host runs.
        command_environment_mode: _CommandEnvironmentMode = (
            "unix" if sandbox is not None else host_command_environment_mode()
        )
        # The store is the session's memory of what the user approved
        permissions = PermissionStore()

        def session_tools(config_getter: Callable[[], VibeConfigSchema]) -> ToolManager:
            tools = ToolManager(
                config_getter,
                defer_mcp=True,
                cwd=workspace.cwd,
                harness_files=harness_files,
                permission_getter=permissions.get_tool_permission,
            )
            if workspace_slot.moved:
                tools.move_to(workspace_slot.workspace.cwd, workspace_slot.entered)
            return tools

        # The MCP and connector projections write the routes they published into
        # this map; the resolver reads it to find the name they were configured
        # under. Both need the same instance, so the context carries it.
        provided_names = ProvidedToolNames()
        permission_config = PermissionConfig(config_orchestrator)
        permission_resolver = UnifiedPermissionResolver(
            session_tools(lambda: permission_config.config),
            permissions,
            config_orchestrator,
            provided_names,
            path_space=workspace.path_space,
            command_environment=command_environment_mode,
            permission_config=permission_config,
            client_permission_resolver=self._client_tools.resolve_permission,
        )
        # Populated once connector discovery completes below; read lazily by
        # SubagentPermissions and derive_config. ``startup_connector_catalog_ref``
        # is only kept as a fallback when ``read_catalog`` returned a catalog
        # outside the in-memory cache (e.g. test doubles), so clearing the real
        # in-memory cache or switching accounts never resurrects a stale catalog.
        startup_connector_catalog_ref: list[ResolvedConnectorCatalog | None] = [None]
        # Per-session adopted web_fetch_source map (keyed by session_id, like
        # classifier_routes) so cold-start, forked, and `/clear` sessions keep
        # their own adopted fetch source for direct-path subagents even after
        # the shared connector catalog updates.
        session_web_fetch_sources: dict[str, Literal["local", "connector", "off"]] = {}

        def resolve_live_web_fetch_source(
            cfg: VibeConfigSchema,
            orchestrator_for_selection: ConfigOrchestrator[VibeConfigSchema],
        ) -> tuple[
            Literal["local", "connector", "off"], ResolvedConnectorCatalog | None
        ]:
            if capabilities.connectors and cfg.enable_connectors:
                live_catalog = self.connector_catalog.cached_catalog(cfg)
                if live_catalog is None:
                    live_catalog = startup_connector_catalog_ref[0]
            else:
                live_catalog = None
            live_selection = (
                self.connector_catalog.resolve_selection(
                    orchestrator_for_selection, live_catalog
                )
                if capabilities.connectors
                else None
            )
            return (
                resolve_web_fetch_source(cfg, live_catalog, live_selection),
                live_catalog,
            )

        def adopted_web_fetch_source(
            session_id: str | None,
        ) -> Literal["local", "connector", "off"]:
            if session_id is not None and session_id in session_web_fetch_sources:
                return session_web_fetch_sources[session_id]
            return resolve_live_web_fetch_source(
                config_orchestrator.config, config_orchestrator
            )[0]

        # Built before the plugins, which hand each declared subagent profile the
        # resolver its calls go through.
        subagent_permissions = SubagentPermissions(
            permission_resolver,
            config_orchestrator,
            session_tools,
            cwd=lambda: workspace_slot.workspace.cwd,
            web_fetch_source_of=adopted_web_fetch_source,
        )
        # A route's endpoint is fixed at derivation, so its key is pinned to the
        # same provider. Constructed once per session and provider, not per
        # derivation: each holds the set of revisions its provider has refused,
        # and a service rebuilt on every derivation would forget them and
        # re-send a rejected key.
        utility_credentials: dict[str, ProviderCredentialService] = {}

        def credentials_for(provider_name: str) -> ProviderCredentialService:
            if provider_name not in utility_credentials:
                utility_credentials[provider_name] = self._provider_credentials(
                    config_orchestrator, provider_name, environment=environment
                )
            return utility_credentials[provider_name]

        # The fast-model probe and the utility model it picks ask with the
        # connection's credential, as the session's model calls do.
        session_utility_credentials = UtilityCredentials(
            platform=self.credentials,
            for_provider=credentials_for,
            run_keys=self._credentials,
        )
        # Read once per session, like the host's own git snapshot: the context
        # describes the workspace as the session found it. Declared before
        # ``_build_plugins`` so ``inherited_child_instructions`` closes over them
        # without any side-effecting mutation inside ``derive_config``.
        sandbox_workspace: SandboxWorkspaceContext | None = None
        sandbox_roots: tuple[Path, ...] = ()
        surface = client_surface(entrypoint)
        # Read once when the session opens so surface, guidance, and plugins
        # stay atomic across any mid-session GrowthBook refresh.
        minimal_harness_prompt = (
            config.experimental_minimal_harness_prompt
            or options.headless
            or entrypoint == "programmatic"
        )

        # A headless run or a session no one watches has no turn to show the plan in.
        run_confirmation = HeadlessRunConfirmation()
        plans_offered = todo_plan and not options.headless and options.todo_plan

        def inherited_child_instructions(
            overrides: Mapping[str, Any], plugin_loadable_skills: Collection[str]
        ) -> str | None:
            current = config_orchestrator.config
            active_profile = agents.active_agent
            profile_prompt, _ = _agent_profile_prompt(active_profile)
            custom_base = options.system_prompt or profile_prompt
            declared = declared_model(overrides)
            child_model_cfg = declared[0] if declared is not None else None
            # Without a prompt of its own the child would run the parent's,
            # whose Plans section asks for a plan nobody sees: the child has no
            # todo tool, and its turns are not shown. The parent's also says a
            # process end wakes it, which no child's process does.
            if not plans_offered and not _process_end_wake_offered(
                current, entrypoint=entrypoint, sandboxed=sandbox is not None
            ):
                if custom_base or child_model_cfg is None:
                    return None
                parent_snippet = _growthbook_model_system_prompt(current)
                child_snippet = _growthbook_model_system_prompt(
                    current, model=child_model_cfg
                )
                if child_snippet == parent_snippet:
                    return None
            loadable = _filter_skill_names(
                plugin_loadable_skills,
                enabled=current.enabled_skills,
                disabled=current.disabled_skills,
            )
            loadable = _filter_skill_names(
                loadable,
                enabled=overrides.get("enabled_skills") or (),
                disabled=overrides.get("disabled_skills") or (),
            )
            return _build_unified_system_instructions(
                current,
                harness_files,
                cwd=workspace_slot.workspace.cwd,
                surface=surface,
                headless=options.headless,
                base=custom_base,
                loadable_skills=loadable,
                extra=active_profile.instructions,
                sandbox_workspace=sandbox_workspace,
                sandbox_roots=sandbox_roots,
                project_instructions=self._project_instructions,
                background_processes=current.enable_background_processes,
                command_environment=command_environment_mode,
                local_desktop=entrypoint == "desktop" and sandbox is None,
                minimal_harness_prompt=minimal_harness_prompt,
                worktree_rule=may_leave_for_a_worktree
                and not workspace_slot.moved
                and enter_worktree_offered(
                    enabled_tools=current.enabled_tools,
                    disabled_tools=current.disabled_tools,
                ),
                orchestration=session_spawner is not None
                and start_session_offered(
                    enabled_tools=current.enabled_tools,
                    disabled_tools=current.disabled_tools,
                ),
                model=child_model_cfg,
                environment=environment,
                apply_shell_guidance=False,
                workspace_assets=self.services.workspace_assets,
            )

        mcp_client_info = (
            desktop_mcp_client_info(
                launch_context.agent_entrypoint,
                name=launch_context.client_name,
                version=launch_context.client_version,
            )
            if launch_context is not None and entrypoint == "desktop"
            else None
        )
        mcp_agent = mcp_user_agent(
            entrypoint,
            desktop_version=mcp_client_info.version if mcp_client_info else None,
        )
        if capabilities.plugins:
            (plugins, plugin_provider, plugin_mcp), _ = await asyncio.gather(
                self._build_plugins(
                    session_config,
                    workspace.cwd,
                    agents=agents,
                    subagent_permissions=subagent_permissions,
                    completion_route=completion_route,
                    inherited_instructions=inherited_child_instructions,
                    user_agent=mcp_agent,
                    client_info=mcp_client_info,
                    supported_parts=supported_plugin_parts,
                    minimal_harness_prompt=minimal_harness_prompt,
                    # Its plugins' stdio servers are discovered as the session
                    # starts them: with the client's variables and ``PATH``.
                    stdio_defaults=mcp_stdio_defaults(
                        None if sandbox is not None else environment, workspace.cwd
                    ),
                ),
                ensure_utility_models_probed(
                    config,
                    features=probe_features,
                    credentials=session_utility_credentials,
                    http_transport_pool=self.services.http_pool.local,
                    launch_context=launch_context,
                    completion_backend=utility_completion_backend,
                ),
            )
        else:
            plugins, plugin_provider, plugin_mcp = self._empty_plugins(
                session_config,
                workspace.cwd,
                agent_tools=(
                    self._agent_tools(
                        session_config,
                        workspace.cwd,
                        subagent_permissions=subagent_permissions,
                        completion_route=completion_route,
                        inherited_instructions=inherited_child_instructions,
                    )
                    if capabilities.subagents
                    else None
                ),
                agents=agents,
            )
            await ensure_utility_models_probed(
                config,
                features=probe_features,
                credentials=session_utility_credentials,
                http_transport_pool=self.services.http_pool.local,
                launch_context=launch_context,
                completion_backend=utility_completion_backend,
            )
        match command_environment_mode:
            case "unix":
                command_environment = RustUnixCommandEnvironment()
            case "git_bash":
                command_environment = RustGitBashCommandEnvironment()
            case "powershell":
                command_environment = RustPowerShellCommandEnvironment()

        # One holder per session, shared by every derivation's adapter config and
        # the context: the Mistral adapter writes the provider correlation id into
        # it, and telemetry forwarding reads it.
        correlation = CorrelationIdHolder()

        # Same lifetime and sharing as ``correlation``: the completion adapter
        # appends each request's shape here, the adapter drains it to telemetry.
        request_sent = RequestSentQueue()
        malformed_tool_calls = MalformedToolCallsQueue()
        # The catalogue answer a reopened session saved; the adapter sets it from
        # the session's pin before the derivation that restores it.
        saved_completion_facts = SavedCompletionFacts()
        # The root and its subagents share the sink: it counts each subagent's
        # agent model calls for ``session/subagents/read``.
        subagent_steps = SubagentSteps()
        # Shared the same way: the sizes of each session's newest model input,
        # which ``session/context/read`` splits the measured usage by.
        model_requests = ModelRequestLog()
        genai_spans = _LazyGenAISpanSink(
            self.services.otel, lambda: config_orchestrator.config
        )
        # Smart Approve's counters outlive every derivation of the session, and
        # every derivation's policy classifies on the route the session adopted.
        smart_approve_sessions = SmartApproveSessions()
        classifier_routes = ClassifierRoutes()

        sandbox_skills = None
        if sandbox is not None:
            from vibe.app_server._sandbox_workspace import (
                read_sandbox_workspace_context,
            )

            try:
                sandbox_roots = tuple(
                    dict.fromkeys(root for root in workspace.roots if root != cwd)
                )
                if config.include_project_context:
                    sandbox_workspace = await read_sandbox_workspace_context(
                        sandbox,
                        config.project_context,
                        cwd=cwd,
                        roots=(cwd, *sandbox_roots),
                    )
                # The model reads skills with tools that run in the sandbox: the
                # host's skills are copied there, and the project's are read there.
                assert self._sandbox_skills is not None
                root_skills = await asyncio.to_thread(
                    host_skills,
                    lambda: config_orchestrator.config,
                    harness_files=harness_files,
                )
                sandbox_skills = await self._sandbox_skills.prepare_session(
                    [
                        *root_skills.values(),
                        *plugins.materialized.resolution.skills.values(),
                    ],
                    roots=(cwd, *sandbox_roots),
                )
            finally:
                # The agent server's abort, however the sandbox reads reported
                # it: some, such as the git context, swallow their failures.
                if self._agent_socket is not None:
                    self._agent_socket.check()
        legacy_store = LegacySessionStore(config_orchestrator.config)

        if capabilities.foreign_hooks:
            hook_result = await asyncio.to_thread(
                load_hooks_from_fs, harness_files=session_config.harness_files
            )
            plugin_hooks, plugin_hook_issues = _runnable_plugin_hooks(plugins)
        else:
            hook_result = None
            plugin_hooks = []
            plugin_hook_issues = []
        principal_scope = self.principal_scope()
        if capabilities.mcp:
            mcp_catalog = await self.mcp_catalog.resolve_catalog(
                config_orchestrator, principal_scope=principal_scope
            )
            if config_orchestrator.config.enable_mcp:
                mcp_catalog = merge_plugin_mcp_into_catalog(
                    mcp_catalog,
                    plugin_mcp,
                    authentication=self.mcp_authentication,
                    principal_scope=principal_scope,
                )
                try:
                    server_names = [server.name for server in mcp_catalog.servers]
                    self._client_tools.check_mcp_server_names(server_names)
                except ClientToolDeclarationError as e:
                    from vibe.app_server._agent_socket import session_open_error

                    raise session_open_error(RunOutcome.USAGE_ERROR, str(e)) from e
        else:
            mcp_catalog = ResolvedMCPCatalog(revision="", servers=())
        connector_catalog = None
        startup_connector_catalog: ResolvedConnectorCatalog | None = None
        if capabilities.connectors:
            try:
                startup_connector_catalog = (
                    await self.connector_catalog.read_catalog(config_orchestrator)
                ).catalog
            except Exception:
                startup_connector_catalog = None
            if (
                startup_connector_catalog is None
                and self._connector_warm_up is not None
                and not self._connector_warm_up.done()
            ):
                try:
                    await asyncio.wait_for(
                        asyncio.shield(self._connector_warm_up), timeout=0.5
                    )
                except (TimeoutError, Exception):
                    pass
                try:
                    startup_connector_catalog = (
                        await self.connector_catalog.read_catalog(config_orchestrator)
                    ).catalog
                except Exception:
                    startup_connector_catalog = None
            in_memory_at_startup = (
                self.connector_catalog.cached_catalog(config) is not None
            )
            startup_connector_catalog_ref[0] = (
                None if in_memory_at_startup else startup_connector_catalog
            )
            connector_selection = self.connector_catalog.resolve_selection(
                config_orchestrator, connector_catalog
            )
        else:
            connector_selection = ResolvedConnectorSelection(
                selection_revision="",
                enable_connectors=False,
                implicit_source_enabled=True,
                connector_settings=(),
                enabled_tools=(),
                disabled_tools=(),
            )
        connector_provider = config.get_mistral_provider()
        connector_base_url = "https://api.mistral.ai"
        if connector_provider is not None:
            connector_base_url = (
                get_server_url_from_api_base(connector_provider.api_base)
                or connector_base_url
            )

        def own_tool_groups(
            config: VibeConfigSchema,
            available_tools: set[str],
            caps: RuntimeContextCapabilities,
            *,
            session_spawn: tuple[SpawnModel, ...] | None,
            web_fetch: bool,
        ) -> list[RustToolGroupDefinition]:
            if not caps.declared_tool_groups:
                return []
            return vibe_tool_groups(
                available_tools,
                enabled_tools=config.enabled_tools,
                disabled_tools=config.disabled_tools,
                session_spawn=session_spawn,
                session_peers=session_peers is not None,
                enter_worktree=agent_worktrees,
                # A headless run ends with its turn, so
                # nothing is left to compact afterwards.
                compact_context=caps.agent_compaction and not options.headless,
                # A sandbox cannot reach the user's project folders.
                projects=agent_projects and sandbox is None,
                pull_request_tools=pull_request_tools_offered(
                    config,
                    entrypoint=entrypoint,
                    sandboxed=sandbox is not None,
                    headless=options.headless,
                ),
                pull_request_list_tools=pull_request_list_tools_offered(
                    config,
                    entrypoint=entrypoint,
                    sandboxed=sandbox is not None,
                    headless=options.headless,
                ),
                cron=caps.scheduled_prompts,
                web_fetch=web_fetch,
                session_peer_rename=(
                    session_peers is not None
                    and session_peers.client_capabilities().session_peer_rename
                ),
                session_peer_restore=(
                    session_peers is not None
                    and session_peers.client_capabilities().session_peer_restore
                ),
                # Goals start work without the user, like loops,
                # so a headless run has none.
                goals=not options.headless,
                session_peer_mark_seen=(
                    session_peers is not None
                    and session_peers.client_capabilities().session_peer_mark_seen
                ),
                session_peer_pin=(
                    session_peers is not None
                    and session_peers.client_capabilities().session_peer_pin
                ),
                web_search=_web_search_available(
                    config,
                    self.credentials,
                    self._session_api_key_policy(entrypoint),
                    connectors_capable=caps.connectors,
                ),
            )

        def derive_config(  # noqa: PLR0914, PLR0915 - one cohesive config derivation
            config: VibeConfigSchema,
            settings: UnifiedSessionSettings,
            candidate: UnifiedConfigCandidate | None = None,
            *,
            catalogue_credentials: PlatformCredentialFactory | None = None,
        ) -> UnifiedRuntimeDerivation:
            # A candidate not installed yet derives from itself throughout.
            orchestrator = (
                config_orchestrator if candidate is None else candidate.orchestrator
            )
            agent_view = agents if candidate is None else candidate.agents
            active_profile = agent_view.active_agent
            active_model = config.get_active_model()
            provider = config.get_provider_for_model(active_model)
            compaction_model = config.get_compaction_model()
            classifier_model_config, classifier_provider_cfg = select_utility_model(
                config,
                feature=UtilityFeature.SMART_APPROVE,
                credentials=session_utility_credentials,
            )
            # Both routes run on the active model's provider.
            release_processes = _release_processes_offered(
                config,
                entrypoint=entrypoint,
                headless=options.headless,
                runtime_type=runtime_type,
                sandboxed=sandbox is not None,
                command_environment=command_environment_mode,
            )
            with self._session_api_key_policy(entrypoint):
                model_facts = compile_session_model_facts(
                    provider,
                    active_model,
                    compaction_model,
                    saved=saved_completion_facts.snapshot,
                    agent_max_tokens=config.agent_max_output_tokens or None,
                    credentials=catalogue_credentials or self.credentials,
                    refused=saved_completion_facts.refused_image_limit,
                )
            derived_tools = ToolManager(
                lambda: config,
                defer_mcp=True,
                cwd=workspace_slot.workspace.cwd,
                harness_files=harness_files,
            )
            available_tools = set(derived_tools.available_tools)
            command_tool_name = _command_tool_name(command_environment_mode)
            bash_timeout = _bash_timeout(
                command_tool_name, config.tools.get(command_tool_name)
            )
            bypass_approval = _effective_bypass_tool_permissions(
                config, options.auto_approve
            )
            if bypass_approval:
                # A bypass skips every prompt, never a refusal: the tools the
                # agent sets to `never` are off, as under the auto-approve policy.
                available_tools -= agent_refused_tools(active_profile)
            # Recomputed on every derivation (including a policy switch) so entering
            # or leaving smart-approve mid-session re-derives the gate live.
            smart_approve = (
                agent_view.active_policy.name == ApprovalPolicyName.SMART_APPROVE
            )
            gate = (
                ToolGate.BYPASS
                if bypass_approval
                else ToolGate.CLASSIFIER
                if smart_approve
                else ToolGate.PROMPT
            )
            max_iterations = settings.max_turns or options.max_turns or 1_000
            session_plugins = plugins if settings.plugins is None else settings.plugins
            # The path the session opened on, not the live switch: a context a
            # move rebuilds must place client plugin tools where it did.
            session_api = (
                config.experimental_local_runtime_session_api
                if settings.session_api is None
                else settings.session_api
            )
            plugin_provider.pin_client_tools_in_core(not session_api)
            oversized: list[ConfigIssue] = []
            if capabilities.skills:
                skill_issues, skills = discover_session_skills(
                    lambda: orchestrator.config,
                    harness_files=harness_files,
                    plugin_skills=session_plugins.materialized.resolution.skills,
                    plugin_contexts=plugin_provider.core_plugins(session_plugins),
                    skill_tool_available="skill" in available_tools,
                    sandbox=sandbox_skills,
                    session_pins=settings.skill_pins,
                    workspace_assets=self.services.workspace_assets,
                )
                if not capabilities.large_skills:
                    from vibe.app_server._target_session_store import (
                        without_oversized_skills,
                    )

                    skills, oversized = without_oversized_skills(skills)
            else:
                skill_issues = []
                skills = SkillProjection(
                    definitions=(),
                    payloads={},
                    model_payloads={},
                    plugin_contexts=(),
                    catalogue=(),
                    registry_versions={},
                )
            self.services.skill_shadows.warn(skills.shadowed)
            # Logged here, not at validation: startup validates the config
            # before the cached layers add the models they provide.
            self.services.missing_models.warn(config.missing_model_warnings)
            # Advertised here, bound by the plugin projection. Both sides measure
            # the same files against the same catalogue, so the names the model
            # reads are the names the Host can spawn.
            profile_prompt, prompt_issue = _agent_profile_prompt(active_profile)
            loadable_skill_names = tuple(skills.model_payloads.keys())
            worktree_rule = (
                may_leave_for_a_worktree
                and not workspace_slot.moved
                and enter_worktree_offered(
                    enabled_tools=config.enabled_tools,
                    disabled_tools=config.disabled_tools,
                )
            )
            orchestration = session_spawner is not None and start_session_offered(
                enabled_tools=config.enabled_tools, disabled_tools=config.disabled_tools
            )

            plugin_agents = session_plugins.materialized.resolution.agents
            if capabilities.subagents:
                workspace_types = workspace_agent_types(agent_view)
                # Only definitions and issues are read here; profiles (including
                # inherited per-model instructions) are bound by ``plugin_provider``.
                agent_types = resolve_agent_types(
                    workspace_types,
                    AgentToolCatalogue(
                        available=frozenset(available_tools),
                        permission_of=lambda name: (
                            derived_tools.get_tool_config(name).permission
                        ),
                        completion_route=completion_route,
                    ),
                    reserved=plugin_agent_names(plugin_agents),
                )
            else:
                workspace_types = ()
                agent_types = ResolvedAgentTypes(
                    definitions=(), profiles=(), issues=(), permission_resolvers={}
                )

            session_spawn = (
                spawn_models(config, credentials=self.credentials)
                if session_spawner is not None
                else None
            )
            web_fetch_source, current_connector_catalog = resolve_live_web_fetch_source(
                config, orchestrator
            )
            if candidate is None and current_connector_catalog is not None:
                provided_names.register_builtin_open_url_aliases(
                    builtin_open_url_aliases(current_connector_catalog)
                )
            derived_permissions = permission_resolver.with_web_fetch_source(
                web_fetch_source
            )
            own_groups = own_tool_groups(
                config,
                available_tools,
                capabilities,
                session_spawn=session_spawn,
                web_fetch=web_fetch_source == "local",
            )
            smart_approve_slot = SmartApproveSlot(
                lambda: ClassifierRoute(
                    model=classifier_model_config,
                    provider=classifier_provider_cfg,
                    credentials=credentials_for(classifier_provider_cfg.name),
                    session_model=active_model,
                    max_tokens=settings.max_tokens,
                    session_reasoning=model_facts.agent_reasoning,
                    pricing=completion_pricing(classifier_model_config),
                    transport=CompletionTransport.from_config(
                        config, http_transport_pool=self.services.http_pool.local
                    ),
                    completion_backend=utility_completion_backend,
                    timeout_s=config.smart_approve_classifier_timeout_seconds,
                )
            )
            completion_attribution = CompletionAttributionHolder()
            completion_affinity = CompletionAffinityHolder()
            smart_approve_in_app_server = (
                config.smart_approve_in_app_server
                if settings.smart_approve_in_app_server is None
                else settings.smart_approve_in_app_server
            )
            tool_policy = (
                local_tool_policy(
                    routes=classifier_routes,
                    sessions=smart_approve_sessions,
                    slot=smart_approve_slot,
                    metadata=lambda: completion_attribution.metadata("classify", 0),
                    affinity_id=completion_affinity.affinity_id,
                    # Not the subagent-counting sink: it counts agent calls only.
                    request_sent=request_sent.record,
                    budget=lambda: completion_budget.budget,
                )
                if smart_approve and smart_approve_in_app_server
                else None
            )
            app_server_tool_groups: tuple[RustToolGroupDefinition, ...] = (
                (
                    *(
                        (
                            RustToolGroupDefinition(
                                name="ui",
                                description="Interactive user interface tools",
                                tools=[
                                    RustProvidedToolDefinition(
                                        name="ask_user_question",
                                        description=AskUserQuestion.get_full_description(),
                                        input_schema=UserQuestionRequest.model_json_schema(),
                                        output_schema=UserQuestionResult.model_json_schema(),
                                        exposure="direct",
                                    )
                                ],
                            ),
                        )
                        if "ask_user_question" in available_tools
                        else ()
                    ),
                    *own_groups,
                    # The client chose these; the tool filters are for
                    # Vibe's own.
                    *self._template_client_tool_groups,
                )
                if capabilities.declared_tool_groups
                else ()
            )
            return UnifiedRuntimeDerivation(
                app_server_tool_groups=app_server_tool_groups,
                web_fetch_source=web_fetch_source,
                runtime=build_unified_runtime_snapshot(
                    orchestrator,
                    agent_view,
                    issues=[
                        *plugin_issues(session_plugins),
                        *skill_issues,
                        *oversized,
                        *(
                            rejection.issue()
                            for rejection in workspace_agent_rejections(agent_view)
                        ),
                        *agent_file_issues(agent_view),
                        *agent_types.issues,
                        *([prompt_issue] if prompt_issue is not None else []),
                        *(
                            _hook_config_issues(hook_result)
                            if hook_result is not None
                            else ()
                        ),
                        *_managed_config_issues(orchestrator),
                        *plugin_hook_issues,
                        *(
                            unoffered_tools_issues(
                                own_tool_groups(
                                    config,
                                    available_tools,
                                    LOCAL_CONTEXT_CAPABILITIES,
                                    session_spawn=session_spawn,
                                    web_fetch=web_fetch_source == "local",
                                ),
                                own_groups,
                            )
                            if capabilities != LOCAL_CONTEXT_CAPABILITIES
                            else ()
                        ),
                        # A trusted home is both a project root and the user
                        # root: report each tool file once.
                        *ignored_tool_settings(
                            dict.fromkeys(
                                tool_dir.resolve()
                                for tool_dir in (
                                    *harness_files.project_tools_dirs,
                                    *harness_files.user_tools_dirs,
                                )
                            )
                        ),
                        *(
                            self._process_settings.issues(config)
                            if self._process_settings is not None
                            else []
                        ),
                    ],
                    skills=skills.catalogue,
                    tools=available_tools,
                    hooks_count=(
                        (len(hook_result.hooks) if hook_result is not None else 0)
                        + len(plugin_hooks)
                    ),
                    auto_approve=options.auto_approve,
                    compaction_threshold=model_facts.agent.compaction_threshold,
                    credentials=self.credentials,
                ),
                skill_payloads=skills.payloads,
                registry_versions=skills.registry_versions,
                skill_load_failures=len(skill_issues),
                profile_warnings=model_facts.warnings,
                completion_catalogue=model_facts.catalogue,
                context_limit_key=model_facts.context_limit_key,
                compaction_limit_key=model_facts.compaction_limit_key,
                active_model_max_images=active_model.max_images,
                compaction_model_max_images=compaction_model.max_images,
                completion_attribution=completion_attribution,
                completion_affinity=completion_affinity,
                smart_approve=smart_approve_slot,
                smart_approve_in_app_server=smart_approve_in_app_server,
                model_system_prompt=(
                    None
                    if (options.system_prompt or profile_prompt)
                    else _growthbook_model_system_prompt(config)
                ),
                # Plugin types last: a plugin keeps a name a workspace agent also claims.
                child_models=(
                    _child_models(
                        (*workspace_types, *plugin_agent_sources(plugin_agents)),
                        child_model,
                    )
                    if capabilities.subagents
                    else {}
                ),
                core_config=RustHarnessConfig(
                    task_id="runtime-template",
                    system_instructions=_build_unified_system_instructions(
                        config,
                        harness_files,
                        cwd=workspace_slot.workspace.cwd,
                        surface=surface,
                        headless=options.headless,
                        base=options.system_prompt or profile_prompt,
                        loadable_skills=loadable_skill_names,
                        extra=active_profile.instructions,
                        sandbox_workspace=sandbox_workspace,
                        sandbox_roots=sandbox_roots,
                        project_instructions=self._project_instructions,
                        background_processes=config.enable_background_processes,
                        command_environment=command_environment_mode,
                        local_desktop=entrypoint == "desktop" and sandbox is None,
                        release_processes=release_processes,
                        process_end_wake=_process_end_wake_offered(
                            config, entrypoint=entrypoint, sandboxed=sandbox is not None
                        ),
                        todo_plan=plans_offered and TODO_TOOL_NAME in available_tools,
                        worktree_rule=worktree_rule,
                        orchestration=orchestration,
                        minimal_harness_prompt=minimal_harness_prompt,
                        workspace_assets=self.services.workspace_assets,
                        environment=environment,
                    ),
                    settings=RustHarnessSettings(
                        prompts=RustPromptSettings(
                            guidance="none" if minimal_harness_prompt else "stock"
                        ),
                        turn=RustTurnSettings(
                            max_iterations=max_iterations,
                            # A cut-off answer is discarded and asked for again
                            # with feedback, at most this many times a turn.
                            output_limit_recovery=(
                                RustRetryOutputLimitRecovery(
                                    max_retries=config.output_limit_retries
                                )
                                if config.output_limit_retries > 0
                                else RustDisabledOutputLimitRecovery()
                            ),
                        ),
                        context=RustContextSettings(
                            compaction=RustAutomaticCompactionPolicy(),
                            model_facts=rust_model_facts(model_facts.agent),
                            compaction_model_input_modalities=(
                                _compaction_model_input_modalities(
                                    model_facts.agent, model_facts.compaction
                                )
                            ),
                            # A separate compaction model's requests take its own
                            # image limit; the agent model compacting with itself
                            # takes the one in `model_facts`.
                            compaction_model_max_images=(
                                model_facts.compaction.max_images
                                if compaction_model != active_model
                                else None
                            ),
                        ),
                        tools=RustToolSettings(
                            # The local Runtime answers `self.wait` from committed
                            # Session input (steering, child results, process
                            # completions). It fails a wait that no subagent,
                            # process or attached session could end. Core offers
                            # the direct `wait` tool only when subagents or
                            # background processes are enabled.
                            model_wait=RustEnabledModelWait(),
                            programmatic=RustProgrammaticToolSettings(
                                max_effects=128,
                                max_operations=1024,
                                max_elapsed_ms=60_000,
                                max_sleep_ms=30_000,
                            ),
                            subagents=(
                                RustEnabledAgentTools(
                                    conversation_forking=False,
                                    # Core tells the model to call it even with no type to list.
                                    operations=[
                                        operation
                                        for operation in DEFAULT_AGENT_OPERATIONS
                                        if operation != "list_configs"
                                        or agent_types.definitions
                                        or resolve_agent_types(
                                            plugin_agent_sources(plugin_agents)
                                        ).definitions
                                    ],
                                )
                                if config.enable_subagents
                                else RustDisabledRuntimeToolFeature()
                            ),
                            background_processes=(
                                RustEnabledRuntimeToolFeature()
                                if config.enable_background_processes
                                else RustDisabledRuntimeToolFeature()
                            ),
                            file_system=FILE_SYSTEM,
                            command_environment=command_environment,
                            large_output=RustFilesystemLargeOutputPolicy(
                                max_output_tokens=LARGE_OUTPUT_MAX_TOKENS,
                                model_visible_output_tokens=LARGE_OUTPUT_VISIBLE_TOKENS,
                            ),
                            bash_timeout=bash_timeout,
                            bash=RustBashSettings(
                                descriptions=(
                                    RustEnabledRuntimeToolFeature()
                                    if config.experimental_enable_bash_descriptions
                                    else RustDisabledRuntimeToolFeature()
                                )
                            ),
                        ),
                    ),
                    capabilities=RustHarnessCapabilitySet(
                        tool_groups=[] if session_api else list(app_server_tool_groups),
                        skills=list(skills.definitions),
                        agent_types=list(agent_types.definitions),
                    ),
                    # No plugins: once a provider is configured its `bind` is
                    # the only source, and a template's would silently win over
                    # none.
                ),
                adapter_config=LocalRuntimeAdapterConfig(
                    provider=provider.name,
                    backend=str(provider.backend),
                    api_style=provider.api_style,
                    base_url=provider.api_base,
                    # A port, not a snapshot: a Vertex token expires inside a
                    # normal session's lifetime, and a re-exported key or a
                    # ``/config`` provider switch has no derivation to ride in
                    # on. Resolution happens at the model call instead, for
                    # this route's provider: a model picked mid-turn is the
                    # active one while the turn still runs on this route.
                    credentials=credentials_for(provider.name),
                    active_model=LocalModelRoute(
                        instruction_bundle=model_facts.agent_instruction_bundle,
                        model=active_model.name,
                        temperature=active_model.temperature,
                        thinking=model_facts.agent_thinking,
                        top_p=active_model.top_p,
                        max_output_tokens=model_facts.agent.max_output_tokens,
                        output_room=output_room(
                            model_facts.agent.context_window,
                            model_facts.agent.compaction_threshold,
                        ),
                        reasoning=model_facts.agent_reasoning,
                        picks_own_sampling=model_facts.agent_picks_own_sampling,
                        signed_thinking_blocks=model_facts.agent_signed_thinking_blocks,
                        pricing=completion_pricing(active_model),
                    ),
                    active_model_alias=active_model.alias,
                    active_agent=active_profile.name,
                    compaction_model=LocalModelRoute(
                        instruction_bundle=model_facts.compaction_instruction_bundle,
                        model=compaction_model.name,
                        temperature=compaction_model.temperature,
                        thinking=model_facts.compaction_thinking,
                        top_p=compaction_model.top_p,
                        max_output_tokens=model_facts.compaction.max_output_tokens,
                        # Compaction input is the agent's context, which reaches
                        # the agent's threshold.
                        output_room=output_room(
                            model_facts.compaction.context_window,
                            model_facts.agent.compaction_threshold,
                        ),
                        reasoning=model_facts.compaction_reasoning,
                        picks_own_sampling=model_facts.compaction_picks_own_sampling,
                        signed_thinking_blocks=(
                            model_facts.compaction_signed_thinking_blocks
                        ),
                        pricing=completion_pricing(compaction_model),
                    ),
                    # Its own route: the classifier may run on another provider.
                    # Set only under smart approve, when the gate runs.
                    classifier_provider=_utility_provider_route(
                        classifier_provider_cfg,
                        session_provider_name=provider.name,
                        credentials=credentials_for(classifier_provider_cfg.name),
                        enabled=smart_approve,
                    ),
                    # Set in every mode: a mid-turn switch into smart approve keeps
                    # the turn's model, which matches the turn's provider.
                    classifier_model=classifier_model_config.name,
                    classifier_pricing=completion_pricing(classifier_model_config),
                    classifier_reasoning=written_reasoning_levels(
                        classifier_model_config
                    ),
                    classifier_timeout_s=config.smart_approve_classifier_timeout_seconds,
                    completion_budget=completion_budget.local,
                    max_tokens=settings.max_tokens,
                    # 0 is how a TOML file turns a limit off.
                    agent_max_tokens=config.agent_max_output_tokens or None,
                    compaction_max_tokens=config.compaction_max_output_tokens or None,
                    compaction_reasoning_limit_tokens=(
                        config.compaction_reasoning_limit_tokens or None
                    ),
                    subagent_max_children=config.max_subagents,
                    subagent_max_concurrent_turns=config.max_concurrent_subagents,
                    session_api=session_api,
                    http_transport_pool=self.services.http_pool.local,
                    thinking=model_facts.agent_thinking,
                    reasoning_field_name=provider.reasoning_field_name,
                    emits_finish_reason=provider.emits_finish_reason,
                    tool_result_images=provider.sends_tool_result_images,
                    extra_headers=with_user_agent(
                        provider.resolved_headers(
                            credential_variables(credentials_for(provider.name))
                        ),
                        provider.backend,
                    ),
                    project_id=provider.project_id,
                    region=provider.region,
                    timeout_s=config.api_timeout,
                    # 0 sets no separate idle limit: silence after the first
                    # output then gets the api_timeout wait too.
                    stream_idle_timeout_s=config.api_stream_idle_timeout or None,
                    # A budget of 0 turns retries off, the stall retry included.
                    retry_max_elapsed_time_s=config.api_retry_max_elapsed_time,
                    enable_system_trust_store=config.enable_system_trust_store,
                    client_certificate=harness_client_certificate(
                        config.tls_client_certificate()
                    ),
                    workspace=workspace_slot.workspace,
                    oversized_results=OversizedResultPolicy(
                        limit_bytes=_OVERSIZED_RESULT_LIMIT_BYTES,
                        excerpt_characters=(
                            LARGE_OUTPUT_VISIBLE_TOKENS * _CHARACTERS_PER_TOKEN
                        ),
                        stand_in_max_characters=_stand_in_max_characters(),
                    ),
                    # The library environment goes on top: a plugin that declares a
                    # Python or Node library is only usable if the search paths
                    # materialization computed reach the process that runs a
                    # command. Materialization already folded the inherited
                    # PYTHONPATH and NODE_PATH into those values, so overriding is
                    # prepending, not discarding.
                    # In a sandbox, commands run with the sandbox's own
                    # environment: these search paths name host directories.
                    env=(
                        {
                            **session_plugins.materialized.process_environment,
                            **VIBE_SESSION_ENV,
                        }
                        if sandbox is None
                        else {}
                    ),
                    # Read at each command and hook, not once per session: a
                    # sign-out reaches the next command of a running session.
                    # A client's own environment replaces this process's.
                    base_env=self._session_base_env(entrypoint, environment),
                    command_environment=command_environment_mode,
                    shell=getattr(
                        derived_tools.get_tool_config(command_tool_name), "shell", None
                    ),
                    release_processes_on_completion=run_confirmation.finished
                    if release_processes
                    else None,
                    process_authority=(
                        "host_shell" if workspace.path_space == "host" else "sandbox"
                    ),
                    bypass_approval=bypass_approval,
                    tool_modes=_rust_tool_modes(
                        available_tools,
                        lambda name: derived_tools.get_tool_config(name).permission,
                        lambda name: derived_tools.get_tool_config(name).allowlist,
                        gate=gate,
                    ),
                    provided_tool_mode=_rust_provided_tool_mode(gate),
                    # The tools the app server declares on the Session API path
                    # (its own and the client's): the permission resolver
                    # decides each, then the user if it asks, never the
                    # classifier. The target runtime's gate pins Vibe's own
                    # tools the same way. A bypass turns this `ask` into
                    # `allow`.
                    declared_tool_mode="ask",
                    permission_resolver=derived_permissions.resolve,
                    refusal_under_bypass=derived_permissions.refusal_under_bypass,
                    tool_policy=tool_policy,
                    skills=skills.model_payloads,
                    correlation_id_sink=correlation.record,
                    request_sent_sink=subagent_steps.counting(request_sent.record),
                    malformed_tool_calls_sink=malformed_tool_calls.record,
                    model_request_sink=model_requests.record,
                    genai_span_sink=genai_spans,
                    sandbox=sandbox,
                    helper_crashes=helper_crashes,
                ),
            )

        def derive(settings: UnifiedSessionSettings) -> UnifiedRuntimeDerivation:
            return derive_config(config_orchestrator.config, settings)

        async def preflight(
            config: VibeConfigSchema,
            settings: UnifiedSessionSettings,
            candidate: UnifiedConfigCandidate | None = None,
        ) -> UnifiedRuntimeDerivation:
            catalogue_credentials = await resolve_catalogue_credentials(
                config, self.credentials
            )
            derivation = await asyncio.to_thread(
                derive_config,
                config,
                settings,
                candidate,
                catalogue_credentials=catalogue_credentials,
            )

            if capabilities.core_preflight:
                await asyncio.to_thread(check_core_config, derivation)
            return derivation

        client_hook_outcomes = ClientHookOutcomeSink()
        session_client_hooks: ClientHooks | None = None
        if capabilities.foreign_hooks and hook_result is not None:
            session_client_hooks = with_outcome_recorder(
                self._client_hooks, client_hook_outcomes.record
            )
            definitions = _foreign_hook_definitions(
                hook_result,
                cwd=cwd,
                plugin_hooks=plugin_hooks,
                session_plugins=plugin_provider.first_bound,
            )
            # Shared by both runtimes: the counts and the Host-fired hooks.
            scoped_post_agent_hooks, main_post_agent_hooks = _post_agent_hook_counts(
                hook_result, plugin_hooks, session_client_hooks
            )
            session_hooks = _session_hooks(hook_result, plugin_hooks=plugin_hooks)
            # Shared by both branches below: each assigns its runtime's own
            # compiled-hooks type, and both satisfy the context Protocol.
            hooks: ContextCompiledHooks
            if runtime_type == "target":
                # The target Session runs its hooks itself (see _target_hooks);
                # merge_agents_md_hook is local-Core-only and skipped.
                from vibe.app_server._hook_compile import (
                    compile_target_hooks,
                    merge_client_hooks as merge_target_client_hooks,
                    with_session_start_context,
                )

                hooks = await asyncio.to_thread(compile_target_hooks, definitions)
                hooks = merge_target_client_hooks(hooks, session_client_hooks)
                hooks = with_session_start_context(hooks, session_hooks)
            else:
                from mistralai_vibe_local_harness.vibe import (
                    CompiledHooks,
                    compile_foreign_hooks,
                    tool_catalog_for_config,
                )
                from vibe.app_server._agents_md_hooks import merge_agents_md_hook

                initial_catalogue_credentials = await resolve_catalogue_credentials(
                    config_orchestrator.config, self.credentials
                )
                template = await asyncio.to_thread(
                    derive_config,
                    config_orchestrator.config,
                    UnifiedSessionSettings(),
                    catalogue_credentials=initial_catalogue_credentials,
                )
                core_config_json = template.core_config.model_dump_json(
                    exclude_none=True
                )
                hooks = await asyncio.to_thread(
                    compile_foreign_hooks,
                    definitions,
                    tool_catalog=lambda: tool_catalog_for_config(core_config_json),
                )
                hooks = merge_client_hooks(hooks, session_client_hooks)
                hooks = merge_agents_md_hook(hooks)
                hooks = _with_session_start_context(hooks, session_hooks)
            hook_type_counts = _hook_type_counts(
                hook_result, plugin_hooks, session_client_hooks
            )
            (
                client_hook_type_counts,
                client_hook_strict_count,
                client_hook_fail_open_count,
            ) = _client_hook_counts(session_client_hooks)
        else:
            # No hooks.toml (or hooks unsupported): empty compiled hooks, typed per
            # runtime — the local Host reads .handlers, the target reads specs.
            if runtime_type == "target":
                from vibe.app_server._hook_compile import CompiledTargetHooks

                hooks = CompiledTargetHooks()
            else:
                from mistralai_vibe_local_harness.vibe import CompiledHooks

                hooks = CompiledHooks()
            scoped_post_agent_hooks = 0
            main_post_agent_hooks = 0
            session_hooks = SessionHooks()
            hook_type_counts = {}
            client_hook_type_counts = {}
            client_hook_strict_count = 0
            client_hook_fail_open_count = 0
        storage_root = self._unified_storage_root(config.session_logging)
        plugin_store = None
        if capabilities.plugins and config.session_logging.enabled:
            plugin_store = self.services.plugin_stores.peek(Path(storage_root))
            if plugin_store is None:
                plugin_store = await asyncio.to_thread(
                    self.services.plugin_stores.get, Path(storage_root)
                )
        return UnifiedSessionContext(
            headless_run_confirmation=run_confirmation,
            storage_root=storage_root,
            session_logging_enabled=config.session_logging.enabled,
            session_web_fetch_sources=session_web_fetch_sources,
            legacy_source_loader=legacy_store.loader(),
            legacy_source_resolver=legacy_store.resolver(),
            plugins=plugins,
            plugin_provider=plugin_provider,
            plugin_mcp=plugin_mcp,
            plugin_store=plugin_store,
            requested_plugins=(
                tuple(requested_plugin_definitions(plugins))
                if capabilities.plugins
                else ()
            ),
            config_orchestrator=config_orchestrator,
            harness_files=harness_files,
            agents=agents,
            org_config_service=self.services.org_config,
            identity_cache=self.services.identity,
            skill_catalog=self.services.skill_catalog,
            experiments_service=self.services.experiments,
            skill_store=self.services.skill_store,
            keep_awake=self.services.keep_awake,
            skill_watch=self.services.skill_watch,
            model_catalog_service=self.services.model_catalog,
            config_changes=self.services.config_changes,
            startup_timing=self.services.startup_timing,
            org_config_key=OrgConfigKeySlot(session_config.org_config_key),
            completion_budget=completion_budget,
            workspace=workspace_slot,
            derive=derive,
            permissions=permission_resolver,
            sandbox_skills=sandbox_skills,
            provided_names=provided_names,
            client_tools=self._client_tools,
            session_spawner=session_spawner,
            session_peers=session_peers,
            reply_route=reply_route,
            hooks=hooks,
            client_hooks=session_client_hooks,
            client_hook_outcomes=client_hook_outcomes,
            post_agent_scoped_hooks_count=scoped_post_agent_hooks,
            post_agent_main_hooks_count=main_post_agent_hooks,
            hook_type_counts=hook_type_counts,
            client_hook_type_counts=client_hook_type_counts,
            client_hook_strict_count=client_hook_strict_count,
            client_hook_fail_open_count=client_hook_fail_open_count,
            session_hooks=session_hooks,
            session_start_contexts=self.session_start_contexts,
            mcp_catalog=mcp_catalog,
            mcp_authorization_provider=self.mcp_authentication,
            mcp_authentication=self.mcp_authentication,
            mcp_principal_scope=principal_scope,
            mcp_catalog_service=self.mcp_catalog if capabilities.mcp else None,
            mcp_cache_root=str(mcp_descriptor_cache_root(config)),
            mcp_discovery_flights=self.services.mcp_discovery.flights(),
            mcp_stdio_pool=self.services.mcp_stdio_pool.pool,
            mcp_enable_system_trust_store=config.enable_system_trust_store,
            mcp_user_agent=mcp_agent,
            mcp_client_info=mcp_client_info,
            mcp_client_certificate=harness_client_certificate(
                config.tls_client_certificate()
            ),
            http_transport_pool=self.services.http_pool.local,
            utility_completion_backend=utility_completion_backend,
            connector_catalog=connector_catalog,
            connector_selection=connector_selection,
            connector_catalog_service=(
                self.connector_catalog if capabilities.connectors else None
            ),
            connector_base_url=connector_base_url,
            # The gateway resolves the connection's credential per call.
            platform_credentials=self.credentials,
            provider_credentials=credentials_for,
            utility_credentials=self.utility_credentials,
            session_utility_credentials=session_utility_credentials,
            preflight=preflight,
            correlation=correlation,
            request_sent=request_sent,
            malformed_tool_calls=malformed_tool_calls,
            subagent_steps=subagent_steps,
            model_requests=model_requests,
            saved_completion_facts=saved_completion_facts,
            smart_approve_sessions=smart_approve_sessions,
            classifier_routes=classifier_routes,
            runtime_type=runtime_type,
            environment=None if sandbox is not None else environment,
        )

    def _session_cwd(self, options: SessionOptions) -> Path:
        if self._sandbox is not None:
            from mistralai_vibe_local_harness.vibe import sandbox_path

            workspace = self._sandbox.workspace
            return sandbox_path(options.cwd or workspace, cwd=workspace)
        return Path(options.cwd or fallback_cwd()).expanduser().resolve()

    async def _build_session_config(
        self,
        options: SessionOptions,
        *,
        org_config: OrgConfigSource = OrgConfigSource.CACHED,
        check_process_settings: bool = True,
    ) -> _SessionConfig:
        """``check_process_settings=False`` leaves the process-settings check to
        the caller: a session build runs it where it can fall back.
        """
        if self._agent_socket is not None:
            self._agent_socket.check()
        # The config is cached and fetched under the account the credential
        # names, an API key or the CLI OIDC session: a keyring read the loop
        # left to a thread is awaited, so a cold cache never builds it as if
        # nobody were signed in.
        await after_keyring_reads(partial(principal_for_credentials, self.credentials))
        cwd = self._session_cwd(options)
        overrides = _session_config_overrides(options)
        if self._sandbox is None:
            workspace_roots = [
                Path(root).expanduser().resolve() for root in options.workspace_roots
            ]
            # The cwd and any worktree the agent entered are never opened as
            # projects (see ``session_harness_files``).
            harness_files = session_harness_files(
                self.harness_files,
                cwd,
                workspace_roots,
                (Path(root) for root in options.access_roots),
            )
            if options.trust_workspace:
                harness_files.trust_store.trust_for_session(cwd)
        else:
            # Only user-level files load: the project's own config, skills and
            # hooks are in the sandbox, and the host's disk at the same path is
            # not them.
            harness_files = self.harness_files.for_session(cwd)
        # A session start applies the org config the process holds, and only
        # waits for one when it holds none: an old one is refreshed in the
        # background, and each open session applies the answer at its next
        # turn boundary. Reads outside a session never fetch, except the
        # picker's config reads when the cache holds nothing.
        org_service = (
            None if org_config is OrgConfigSource.NONE else self.services.org_config
        )
        fetch_outcome: AdminConfigApplyResult | None = None
        config_inputs = await asyncio.to_thread(session_config_inputs, harness_files)

        async def build(
            prefetched: tuple[OrgConfigKey, AdminConfigApplyResult] | None = None,
        ) -> BuiltSessionConfig:
            nonlocal fetch_outcome
            config_orchestrator = await build_session_orchestrator(
                overrides, harness_files=harness_files, credentials=self.credentials
            )
            pre_org_config = config_orchestrator.config
            if org_config is OrgConfigSource.ENSURED:
                ensured_key = await org_config_key(
                    config_orchestrator, self.credentials
                )
                if prefetched is not None and ensured_key == prefetched[0]:
                    fetch_outcome = prefetched[1]
                else:
                    fetch_outcome = (
                        OIDC_TENANT_UNRESOLVED
                        if ensured_key is None
                        and oidc_tenant_unresolved(
                            config_orchestrator.config, self.credentials
                        )
                        else await self.services.org_config.ensure(ensured_key)
                    )
            org_key, tried, saved_failure = await apply_cached_layers(
                config_orchestrator,
                org_service,
                self.credentials,
                model_catalog=self.services.model_catalog,
                experiments=self.services.experiments,
            )
            return BuiltSessionConfig(
                config_orchestrator,
                pre_org_config=pre_org_config,
                org_config_key=org_key,
                org_config_tried=tried,
                org_config_failure=saved_failure,
            )

        config_key = SessionConfigKey.of(
            cwd,
            overrides,
            org_config=org_service is not None,
            harness_files=harness_files,
            credentials=self.credentials,
        )
        try:
            if org_config is OrgConfigSource.ENSURED:
                built = await self._load_ensured_session_config(
                    config_key,
                    cwd,
                    overrides,
                    harness_files,
                    org_service,
                    build,
                    lambda: fetch_outcome is None,
                )
            else:
                built = await self.services.session_configs.get(
                    config_key,
                    harness_files,
                    org_service,
                    build,
                    self.credentials,
                    experiments=self.services.experiments,
                    model_catalog=self.services.model_catalog,
                )
        except ValidationError as exc:
            raise InvalidConfigError.from_validation_error(exc) from exc
        config_orchestrator = built.config_orchestrator
        # What the build set the process's TLS to, before the org config, set
        # again for a reused build: the process follows the latest config.
        configure_ssl_context(
            enable_system_trust_store=built.pre_org_config.enable_system_trust_store,
            client_certificate=built.pre_org_config.tls_client_certificate(),
        )
        org_key = built.org_config_key
        tried = built.org_config_tried
        saved_failure = built.org_config_failure
        # After the org config: it can set the process-wide trust store too.
        if check_process_settings and self._process_settings is not None:
            self._process_settings.check(config_orchestrator.config)
        # Every session crosses this config build, and the unified harness
        # never constructs the legacy agent loop, so the sweep starts here.
        start_restrict_session_log_permissions(
            config_orchestrator.config.session_logging
        )
        return _SessionConfig(
            config_orchestrator=config_orchestrator,
            harness_files=harness_files,
            org_config_key=org_key,
            org_config=OrgConfigAttempt(
                org_config,
                saved=tried if saved_failure is None else None,
                fetch_outcome=fetch_outcome,
                saved_failure=saved_failure,
                considered=tried,
            ),
            org_config_changed_session_logging=(
                tried is not None
                and saved_failure is None
                and built.pre_org_config.session_logging
                != config_orchestrator.config.session_logging
            ),
            config_inputs=config_inputs,
        )

    def _empty_plugins(
        self,
        session_config: _SessionConfig,
        cwd: Path,
        *,
        agent_tools: AgentToolsFactory | None = None,
        agents: AgentManager | None = None,
    ) -> tuple[SessionPlugins, UnifiedPluginProvider, PluginMCPCatalog]:
        """No plugins; with ``agent_tools``, the provider still resolves the
        agents of the user's and the project's agents folders, as
        ``_build_plugins``' provider does.
        """
        from vibe.app_server._plugin_mcp import PluginMCPCatalog
        from vibe.app_server._plugins import SessionPlugins, UnifiedPluginProvider
        from vibe.core.plugins._materialize import MaterializedPluginSet
        from vibe.core.plugins._native import ResolvedPluginSet
        from vibe.core.plugins._snapshot import ResolvedPluginSnapshot
        from vibe.core.tools.mcp.registry import MCPRegistry

        config = session_config.config_orchestrator.config
        workdir = session_config.harness_files.cwd or cwd
        resolution = ResolvedPluginSet(
            plugins=(),
            skills={},
            mcp_servers=(),
            runtime_hooks=(),
            knowledge=(),
            agents=(),
            libraries=(),
            connectors=(),
            issues=(),
        )
        plugins = SessionPlugins(
            materialized=MaterializedPluginSet.empty(resolution),
            snapshot=ResolvedPluginSnapshot(),
            workdir=workdir,
        )
        plugin_mcp = PluginMCPCatalog(MCPRegistry(), self.mcp_authentication)
        provider = UnifiedPluginProvider(
            storage_root=Path(config.session_logging.save_dir),
            workdir=workdir,
            installed_roots={},
            agent_tools=agent_tools,
            agent_types=(
                (lambda: workspace_agent_types(agents))
                if agent_tools is not None and agents is not None
                else None
            ),
            agent_rejections=(
                (lambda: workspace_agent_rejections(agents))
                if agent_tools is not None and agents is not None
                else None
            ),
        )
        return plugins, provider, plugin_mcp

    async def _load_ensured_session_config(
        self,
        config_key: SessionConfigKey,
        cwd: Path,
        overrides: dict[str, object],
        harness_files: HarnessFilesManager,
        org_service: OrgConfigService | None,
        build: Callable[
            [tuple[OrgConfigKey, AdminConfigApplyResult] | None],
            Awaitable[BuiltSessionConfig],
        ],
        fetch_succeeded: Callable[[], bool],
    ) -> BuiltSessionConfig:
        cached = await self.services.session_configs.peek(
            config_key,
            harness_files,
            org_service,
            self.credentials,
            experiments=self.services.experiments,
            model_catalog=self.services.model_catalog,
        )
        prefetched: tuple[OrgConfigKey, AdminConfigApplyResult] | None = None
        if cached is not None and not oidc_tenant_unresolved(
            cached.pre_org_config, self.credentials
        ):
            if cached.org_config_key is None:
                return cached
            if await self.services.org_config.load(cached.org_config_key) is not None:
                ensured_outcome = await self.services.org_config.ensure(
                    cached.org_config_key
                )
                reloaded = await self.services.org_config.load(cached.org_config_key)
                if (
                    ensured_outcome is None
                    and reloaded is not None
                    and (reloaded or None) == cached.org_config_tried
                ):
                    return cached
                if ensured_outcome is not None:
                    prefetched = (cached.org_config_key, ensured_outcome)
        snapshot = self.services.session_configs.begin_build(
            harness_files,
            experiments=self.services.experiments,
            model_catalog=self.services.model_catalog,
        )
        fresh = await build(prefetched)
        if not fetch_succeeded():
            return fresh
        store_key = SessionConfigKey.of(
            cwd,
            overrides,
            org_config=org_service is not None,
            harness_files=harness_files,
            credentials=self.credentials,
        )
        self.services.session_configs.store(
            store_key,
            snapshot,
            fresh,
            self.credentials,
            experiments=self.services.experiments,
            model_catalog=self.services.model_catalog,
        )
        return replace(fresh, config_orchestrator=fresh.config_orchestrator.copy())

    def _agent_tools(
        self,
        session_config: _SessionConfig,
        cwd: Path,
        *,
        subagent_permissions: SubagentPermissions,
        completion_route: Callable[[Mapping[str, Any]], DeclaredCompletionRoute | None],
        inherited_instructions: Callable[
            [Mapping[str, Any], Collection[str]], str | None
        ],
    ) -> AgentToolsFactory:
        """The catalogue each declared agent's profile is measured against."""

        def agent_tools(session_id: str | None = None) -> AgentToolCatalogue:
            # Re-derived per bind rather than captured: a ``config/write`` re-binds,
            # and a ceiling measured against the catalogue the session started with
            # would keep denying a child a tool the user has since enabled.
            current = session_config.config_orchestrator.config
            tools = ToolManager(
                lambda: current,
                defer_mcp=True,
                cwd=cwd,
                harness_files=session_config.harness_files,
            )
            available = frozenset(tools.available_tools)
            return AgentToolCatalogue(
                available=available,
                permission_of=lambda name: tools.get_tool_config(name).permission,
                permission_resolver=lambda overrides: subagent_permissions.resolver_for(
                    overrides, session_id=session_id
                ),
                completion_route=completion_route,
                inherited_instructions=inherited_instructions,
            )

        return agent_tools

    async def _build_plugins(  # noqa: PLR0913 - session plugin dependencies
        self,
        session_config: _SessionConfig,
        cwd: Path,
        *,
        agents: AgentManager,
        subagent_permissions: SubagentPermissions,
        completion_route: Callable[[Mapping[str, Any]], DeclaredCompletionRoute | None],
        inherited_instructions: Callable[
            [Mapping[str, Any], Collection[str]], str | None
        ],
        user_agent: str,
        client_info: MCPClientInfo | None,
        supported_parts: frozenset[UnsupportedPart] = frozenset(),
        minimal_harness_prompt: bool = False,
        stdio_defaults: MCPStdioDefaults | None = None,
    ) -> tuple[SessionPlugins, UnifiedPluginProvider, PluginMCPCatalog]:
        """The Host's own resolve, and the provider the Runtime binds through.

        One call, because both need the same MCP catalog and connector registry
        and building them twice would open two MCP client pools for one session.
        """
        from vibe.app_server._plugins import (
            UnifiedPluginProvider,
            installed_plugin_scopes,
            plugin_scan_inputs,
            requested_plugin_definitions,
            resolve_session_plugins,
            session_builtin_plugin_roots,
        )
        from vibe.core.plugins.remote import refresh_remote_plugins

        config = session_config.config_orchestrator.config
        await refresh_remote_plugins(config, self.credentials, trigger="session_start")
        scanned_config_inputs = await asyncio.to_thread(
            plugin_scan_inputs,
            session_config.harness_files,
            config_inputs=session_config.config_inputs,
        )
        plugin_mcp = self._build_plugin_mcp_catalog(
            config,
            user_agent=user_agent,
            client_info=client_info,
            stdio_defaults=stdio_defaults,
        )
        connector_registry = await self._build_connector_registry(
            session_config.config_orchestrator
        )
        builtin_plugin_roots = session_builtin_plugin_roots(
            self._builtin_plugin_roots, minimal_harness_prompt=minimal_harness_prompt
        )
        plugins = await resolve_session_plugins(
            session_config.harness_files,
            config_orchestrator=session_config.config_orchestrator,
            plugin_mcp=plugin_mcp,
            connector_registry=connector_registry,
            builtin_plugin_roots=builtin_plugin_roots,
            credentials=self.credentials,
            workspace_assets=self.services.workspace_assets,
        )

        agent_tools = self._agent_tools(
            session_config,
            cwd,
            subagent_permissions=subagent_permissions,
            completion_route=completion_route,
            inherited_instructions=inherited_instructions,
        )
        provider = UnifiedPluginProvider(
            storage_root=Path(config.session_logging.save_dir),
            workdir=session_config.harness_files.cwd or cwd,
            installed_roots={
                plugin.name: plugin.root
                for plugin in plugins.materialized.resolution.plugins
            },
            installed_scopes=installed_plugin_scopes(plugins),
            config_orchestrator=session_config.config_orchestrator,
            plugin_mcp=plugin_mcp,
            connector_registry=connector_registry,
            # Kept so ``plugin/reload`` repeats this resolve. A rescan that
            # walked elsewhere would report the session's plugins uninstalled.
            harness_files=session_config.harness_files,
            agent_tools=agent_tools,
            builtin_plugin_roots=builtin_plugin_roots,
            # Read per bind for the same reason as the catalogue above: an
            # agent file edited mid-session reaches the next bind.
            agent_types=lambda: workspace_agent_types(agents),
            agent_rejections=lambda: workspace_agent_rejections(agents),
            sandbox_skills=self._sandbox_skills,
            client_tool_groups=self._client_tool_groups,
            # The Session API path declares them in ``AgentHarnessState.tools``: a
            # plugin group of the same name would clash with the declaration.
            # Each derivation pins it to the session's path.
            client_tools_in_core=not config.experimental_local_runtime_session_api,
            credentials=self.credentials,
            supported_parts=supported_parts,
            installed_definitions=requested_plugin_definitions(plugins),
            scanned_config_inputs=scanned_config_inputs,
            workspace_assets=self.services.workspace_assets,
        )
        # The process-wide runner checks the caller's session against these.
        provider.observe_bind_commits(self._remember_bound_plugins)
        provider.observe_releases(self._forget_bound_plugins)
        return (plugins, provider, plugin_mcp)

    def _build_plugin_mcp_catalog(
        self,
        config: VibeConfigSchema,
        *,
        user_agent: str,
        client_info: MCPClientInfo | None,
        stdio_defaults: MCPStdioDefaults | None = None,
    ) -> PluginMCPCatalog:
        # Its own registry and descriptor cache: plugin sources are discovered
        # under private aliases and must not collide with the config-owned
        # catalogue. The auth service behind both is the same. The cache is
        # shared with other sessions: a stdio server's tools are kept under
        # the program ``stdio_defaults``' ``PATH`` finds.
        from vibe.app_server._mcp_paths import plugin_mcp_descriptor_cache_root
        from vibe.app_server._plugin_mcp import PluginMCPCatalog
        from vibe.core.tools.mcp.registry import MCPRegistry

        cache_root = plugin_mcp_descriptor_cache_root(config)
        return PluginMCPCatalog(
            MCPRegistry(
                descriptor_cache_root=cache_root,
                user_agent=user_agent,
                client_info=client_info,
                stdio_defaults=stdio_defaults,
            ),
            self.mcp_authentication,
            descriptor_cache_root=cache_root,
            principal_scope=self.principal_scope,
        )

    async def _build_connector_registry(
        self, orchestrator: ConfigOrchestrator[VibeConfigSchema]
    ) -> ConnectorRegistry | None:
        from vibe.core.platform_auth._mistral import mistral_credentials
        from vibe.core.tools.connectors.connector_registry import (
            ConnectorAuthAction,
            ConnectorCatalogEntry,
            ConnectorRegistry,
            ConnectorToolDefinition,
        )

        if mistral_credentials(orchestrator.config, self.credentials) is None:
            return None
        # The cache only: opening a session never waits on the connector
        # service. With nothing cached, plugin connectors resolve as unavailable,
        # as an unreachable service does.
        catalog = await self.connector_catalog.read_cached_catalog(orchestrator)
        entries = (
            tuple(
                ConnectorCatalogEntry(
                    connector_id=connector.raw_id,
                    alias=connector.alias,
                    display_name=connector.display_name,
                    ready=connector.ready,
                    auth_action=(
                        ConnectorAuthAction(connector.auth_action)
                        if connector.auth_action != "unknown"
                        else ConnectorAuthAction.NONE
                    ),
                    tools=tuple(
                        ConnectorToolDefinition(
                            name=tool.raw_name,
                            description=tool.description,
                            input_schema=dict(tool.input_schema),
                        )
                        for tool in connector.tools
                    ),
                    diagnostic="; ".join(connector.diagnostics) or None,
                )
                for connector in catalog.connectors
            )
            if catalog is not None
            else ()
        )
        return ConnectorRegistry(entries)


async def create_harness_server(  # noqa: PLR0913 - one hook per own-channel use
    transport: JsonRpcTransport,
    *,
    transport_kind: TransportKind,
    process: HarnessProcess,
    account_gateway: AccountGateway | None = None,
    identity_gateway: IdentityGateway | None = None,
    open_sessions: OpenSessions | None = None,
    left_turns: LeftTurns | None = None,
    scheduled_loops: ScheduledLoopRegistry | None = None,
    open_left_turn_channel: OpenLeftTurnChannel | None = None,
    open_loop_channel: OpenLoopChannel | None = None,
    list_on_own_channel: ListOnOwnChannel | None = None,
    request_on_own_channel: RequestOnOwnChannel | None = None,
    left_turn_session: str | None = None,
    warm_connectors: bool = False,
    park_on_close: bool = True,
    client_pid: int | None = None,
    allow_client_hooks: bool = True,
) -> HarnessServer:
    """Build a server over ``transport``. With ``open_sessions`` and
    ``park_on_close``, a session still running when its channel closes is
    parked there for another channel.

    ``account_gateway``/``identity_gateway`` reach the platform API and are left
    unset in production, where ``AppServer`` builds the HTTP ones. They exist so
    a test can drive the account and identity surfaces over either backend
    without a network.
    """
    from vibe.app_server.server import AppServer

    def configure_client_hooks(
        definitions: Sequence[ClientHookDefinitionParams], runner: ClientHookRunner
    ) -> None:
        if definitions and (open_sessions is not None or not allow_client_hooks):
            raise ValueError("Client hooks require a dedicated client session host")
        process.configure_client_hooks(definitions, runner)

    server = AppServer(
        transport,
        transport_kind=transport_kind,
        host_handler=process.host_handler,
        session_backend_host_factory=process.create_session_backend_host,
        mcp_catalog_service=process.mcp_catalog,
        connector_catalog_service=process.connector_catalog,
        plugin_catalog_service=process.plugin_catalog,
        imports_service=process.imports,
        storage_usage=process.services.storage_usage,
        startup_timing=process.services.startup_timing,
        config_changes=process.services.config_changes,
        vibe_bot_sessions=process.services.vibe_bot_sessions,
        local_mcp_tools=process.new_local_mcp_tools,
        session_hosts=process.services.session_hosts,
        account_gateway=account_gateway or process.services.account_reads,
        identity_gateway=identity_gateway,
        oidc_tenants=process.services.oidc_tenants,
        platform_credential_lenders=process.services.platform_credential_lenders,
        configure_agent_plugins=process.configure_agent_plugins,
        configure_client_hooks=configure_client_hooks,
        open_sessions=open_sessions,
        # Only a multiplexed process holds many clients' sessions at once.
        resident_sessions=None
        if open_sessions is None
        else process.services.resident_sessions,
        left_turns=left_turns,
        scheduled_loops=scheduled_loops,
        open_left_turn_channel=open_left_turn_channel,
        open_loop_channel=open_loop_channel,
        list_on_own_channel=list_on_own_channel,
        request_on_own_channel=request_on_own_channel,
        left_turn_session=left_turn_session,
        # Only Desktop's multiplexed processes share an owner's turns.
        turns_in_flight_peers=None
        if open_sessions is None
        else process.services.turns_in_flight_peers,
        session_states=process.services.session_states,
        settled_callbacks=process.services.settled_callbacks,
        on_initialized=process.start_connector_warm_up if warm_connectors else None,
        invalidate_account=process.services.invalidate_account,
        refresh_experiments=process.services.open_sessions.refresh_experiments_for_auth_change,
        park_on_close=park_on_close,
        client_pid=client_pid,
        # Agent-socket mode subscribes to backend notifications on host creation;
        # all other connections only need the backend host once a session RPC runs.
        lazy_session_backend_host=process._agent_socket is None,
    )
    # One process per channel, except the in-process host, which every
    # connection of one entry point shares: the selection is the same for all.
    process.credentials.bind(server.session_link.platform_credentials)
    process.bind_api_key_policy(
        server.session_link.api_key_policy, environment=server.session_link.environment
    )
    process.bind_principal_scope(server.session_link.principal_scope)
    if open_sessions is not None:
        open_sessions.add_channel(server)
    return HarnessServer(
        _server=server,
        _transport=transport,
        _reconnectable=transport_kind == "in_process",
    )


UNOFFERED_TOOLS_NOTICE = (
    "This session runs on the target runtime, which does not offer these tools yet: "
)


def unoffered_tools_issues(
    local_groups: Sequence[RustToolGroupDefinition],
    groups: Sequence[RustToolGroupDefinition],
) -> list[ConfigIssue]:
    """The tools a local Session would offer that ``groups`` leave out."""
    offered = {tool.name for group in groups for tool in group.tools}
    lacking = [
        tool.name
        for group in local_groups
        for tool in group.tools
        if tool.name not in offered
    ]
    if not lacking:
        return []
    return [
        ConfigIssue(file="", message=f"{UNOFFERED_TOOLS_NOTICE}{', '.join(lacking)}.")
    ]


def _hook_config_issues(result: HookConfigResult) -> list[ConfigIssue]:
    """Project hooks.toml parse/duplicate diagnostics onto the session's issues.

    ``load_hooks_from_fs`` skips an invalid or conflicting file's hooks and records why
    on ``result.issues``. Surfacing them as session notices (rather than dropping them
    silently) matches the legacy loop, which projects ``hook_config_issues``.
    """
    return [
        ConfigIssue(file=str(issue.file), message=issue.message)
        for issue in result.issues
    ]


def _managed_config_issues(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
) -> list[ConfigIssue]:
    layer = local_managed_layer(orchestrator)
    if layer is None or layer.load_problem is None:
        return []
    return [ConfigIssue(file=str(layer.file_path), message=layer.load_problem)]


def _foreign_hook_definitions(
    result: HookConfigResult,
    *,
    cwd: Path,
    plugin_hooks: Sequence[RuntimeHookDefinition] = (),
    session_plugins: Callable[[str], SessionPlugins | None] | None = None,
) -> list[Any]:
    """Map the session's hook declarations to harness hook definitions, in run order.

    ``result.hooks`` are the parsed ``[[hooks]]`` of the managed, project and user
    hooks files; ``plugin_hooks`` are those native plugins ship. They run managed
    files, project file, project plugins, user file, then global plugins.

    ``source`` scopes the binding id (``f"{source}:{name}"``). A user hook is labelled
    ``"user"`` and a project hook the session cwd, so a persisted project binding cannot be
    matched by a same-named user hook on a resume where project trust has since been lost.
    A plugin hook is named ``<plugin>:<hook>`` and labelled ``plugin:user`` when the plugin
    is global, ``plugin:<cwd>`` when it ships with the project, for the same reason.

    A plugin hook runs against the plugin files the session pinned, like the plugin's
    MCP servers: ``session_plugins`` names them per run, from the session id. It is
    the set the session started with, so a hook's files stay those of the command it
    was compiled from after a ``/reload-plugins``. The installed plugin is only the
    fallback for a session with no plugins bound.
    """
    from vibe.app_server._hook_compile import ForeignHookDefinition
    from vibe.app_server._plugins import pinned_plugin_hook

    cwd_source = str(cwd)

    def from_file(hook: HookConfig) -> Any:
        match result.scopes.get(hook.name, HookFileScope.PROJECT):
            case HookFileScope.MANAGED:
                source = "managed"
            case HookFileScope.USER:
                source = "user"
            case HookFileScope.PROJECT:
                source = cwd_source
        return ForeignHookDefinition(
            name=hook.name,
            point=hook.type.value,
            command=hook.command,
            source=source,
            match=hook.match,
            timeout_s=hook.timeout if hook.timeout is not None else 60.0,
            strict=hook.strict,
        )

    def from_plugin(hook: RuntimeHookDefinition) -> Any:
        scope = cwd_source if hook.source is HookSource.PROJECT_PLUGIN else "user"

        def process(context: Any) -> Any:
            # A subagent that runs without integrations binds no plugins of its own;
            # its hooks then follow the parent's.
            bound = None
            if session_plugins is not None:
                bound = session_plugins(context.session_id)
                if bound is None and context.parent_session_id:
                    bound = session_plugins(context.parent_session_id)
            pinned = pinned_plugin_hook(bound, hook)
            return HookProcess(cwd=pinned.cwd, env=dict(pinned.environment))

        return ForeignHookDefinition(
            name=hook.config.name,
            point=hook.config.type.value,
            command=hook.config.command,
            source=f"plugin:{scope}",
            match=hook.config.match,
            timeout_s=hook.config.timeout if hook.config.timeout is not None else 60.0,
            strict=hook.config.strict,
            process=process,
        )

    # The Host runs its own hooks (see ``_host_hooks``).
    file_hooks = [
        from_file(hook) for hook in result.hooks if hook.type not in HOST_HOOK_TYPES
    ]
    turn_plugin_hooks = [
        h for h in plugin_hooks if h.config.type not in HOST_HOOK_TYPES
    ]
    ordered = [
        *(hook for hook in file_hooks if hook.source == "managed"),
        *(hook for hook in file_hooks if hook.source == cwd_source),
        *(
            from_plugin(h)
            for h in turn_plugin_hooks
            if h.source is HookSource.PROJECT_PLUGIN
        ),
        *(hook for hook in file_hooks if hook.source == "user"),
        *(
            from_plugin(h)
            for h in turn_plugin_hooks
            if h.source is HookSource.GLOBAL_PLUGIN
        ),
    ]
    return [replace(hook, order=index) for index, hook in enumerate(ordered)]


def _with_session_start_context(hooks: Any, session_hooks: SessionHooks) -> Any:
    """Bind the builtin hook that hands session_start context to the next message.

    Only when the session has session_start hooks. Bound after the user's own
    pre_agent hooks, so the context lands after whatever they did to the message.
    """
    if not session_hooks.session_start:
        return hooks
    order = max((binding.order for binding in hooks.bindings), default=-1) + 1
    return replace(
        hooks, bindings=(*hooks.bindings, session_start_context_binding(order))
    )


def _session_hooks(
    result: HookConfigResult, *, plugin_hooks: Sequence[RuntimeHookDefinition] = ()
) -> SessionHooks:
    """The hooks the Host fires itself, by type, in the same order as turn hooks."""

    def scope_of(hook: HookConfig) -> HookFileScope:
        return result.scopes.get(hook.name, HookFileScope.PROJECT)

    def from_config(hook: HookConfig) -> HostHook:
        return HostHook(
            name=hook.name,
            command=hook.command,
            match=hook.match,
            timeout_s=hook.timeout if hook.timeout is not None else 60.0,
        )

    def from_plugin(hook: RuntimeHookDefinition) -> HostHook:
        return replace(
            from_config(hook.config),
            cwd=hook.cwd,
            env=dict(hook.environment),
            plugin_hook=hook,
        )

    def of_type(hook_type: HookType) -> tuple[HostHook, ...]:
        declared = [h for h in result.hooks if h.type is hook_type]
        shipped = [h for h in plugin_hooks if h.config.type is hook_type]
        return (
            *(from_config(h) for h in declared if scope_of(h) is HookFileScope.MANAGED),
            *(from_config(h) for h in declared if scope_of(h) is HookFileScope.PROJECT),
            *(from_plugin(h) for h in shipped if h.source is HookSource.PROJECT_PLUGIN),
            *(from_config(h) for h in declared if scope_of(h) is HookFileScope.USER),
            *(from_plugin(h) for h in shipped if h.source is HookSource.GLOBAL_PLUGIN),
        )

    return SessionHooks(
        notification=of_type(HookType.NOTIFICATION),
        session_start=of_type(HookType.SESSION_START),
        session_end=of_type(HookType.SESSION_END),
    )


def _hook_type_counts(
    result: HookConfigResult,
    plugin_hooks: Sequence[RuntimeHookDefinition] = (),
    client_hooks: ClientHooks | None = None,
) -> dict[HookType, int]:
    """How many hooks of each type the session runs: ``hooks.toml``, plugins, and client."""
    counts = dict.fromkeys(HookType, 0)
    for hook in [*result.hooks, *(h.config for h in plugin_hooks)]:
        counts[hook.type] += 1
    if client_hooks is not None:
        for spec in client_hooks.specs:
            counts[HookType(spec.hook_type)] += 1
    return counts


def _client_hook_counts(
    client_hooks: ClientHooks | None,
) -> tuple[dict[HookType, int], int, int]:
    """Per-type counts and strict/fail-open counts for client-callback hooks."""
    counts = dict.fromkeys(HookType, 0)
    strict = 0
    fail_open = 0
    if client_hooks is not None:
        for spec in client_hooks.specs:
            counts[HookType(spec.hook_type)] += 1
            if spec.strict:
                strict += 1
            else:
                fail_open += 1
    return counts, strict, fail_open


def _runnable_plugin_hooks(
    plugins: SessionPlugins,
) -> tuple[list[RuntimeHookDefinition], list[ConfigIssue]]:
    """The plugin hooks Vibe can run, and a notice for each one it cannot.

    Only hooks written for Vibe run: a hook a Claude Code or Kimi plugin declared speaks
    that tool's protocol (exit code 2 to block, camelCase fields), and running it as a
    Vibe hook would let a blocking guard silently allow everything.
    """
    runnable: list[RuntimeHookDefinition] = []
    skipped: dict[tuple[str, HookProtocol], list[RuntimeHookDefinition]] = {}
    for hook in plugins.materialized.resolution.runtime_hooks:
        if hook.protocol is HookProtocol.VIBE:
            runnable.append(hook)
            continue
        skipped.setdefault((hook.plugin_name or "", hook.protocol), []).append(hook)
    issues = [
        ConfigIssue(
            file=next(
                (str(hook.config_file) for hook in hooks if hook.config_file), plugin
            ),
            message=(
                f"Plugin {plugin!r} declares {len(hooks)} hook(s) written for "
                f"{protocol.value}; they do not run in Vibe yet"
            ),
        )
        for (plugin, protocol), hooks in skipped.items()
    ]
    return runnable, issues


def _post_agent_hook_counts(
    result: HookConfigResult,
    plugin_hooks: Sequence[RuntimeHookDefinition] = (),
    client_hooks: ClientHooks | None = None,
) -> tuple[int, int]:
    """Count the scoped post_agent hooks (a ``match`` other than ``*``), and those
    selecting ``main``, across ``hooks.toml`` files, runnable plugin hooks, and
    client hooks.

    ``main`` is tested the way the Runtime tests a main session with no agent name, so a
    broad pattern such as ``re:.*`` counts in both.
    """
    configs = [*result.hooks, *(hook.config for hook in plugin_hooks)]
    matches: list[str | None] = [
        hook.match for hook in configs if hook.type is HookType.POST_AGENT
    ]
    if client_hooks is not None:
        matches.extend(
            spec.match for spec in client_hooks.specs if spec.hook_type == "post_agent"
        )
    return count_scoped_post_agent_matches(matches)


def _effective_bypass_tool_permissions(
    config: VibeConfigSchema, requested: bool
) -> bool:
    """Resolve the tool-approval bypass from the session flag and the config.

    ``requested`` is the session-wide ``--auto-approve``/``--yolo`` option and
    ``config.bypass_tool_permissions`` covers the config path (including the
    auto-approve agent's profile override). A policy setting that disables the
    auto-approve mode (``enable_auto_approve = false``) clamps both: the flag is
    a request, not a right.
    """
    return (requested or config.bypass_tool_permissions) and config.enable_auto_approve


def build_runtime_snapshot(
    options: SessionOptions,
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema],
    harness_files: HarnessFilesManager,
    *,
    issues: Sequence[ConfigIssue] = (),
) -> RuntimeSnapshot:
    agents = AgentManager(
        config_orchestrator,
        options.agent,
        harness_files=harness_files,
        initial_policy=options.approval_policy,
    )
    return build_unified_runtime_snapshot(
        config_orchestrator, agents, issues=issues, auto_approve=options.auto_approve
    )


def build_unified_runtime_snapshot(
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema],
    agents: AgentManager,
    *,
    issues: Sequence[ConfigIssue] = (),
    skills: Iterable[SkillInfo] = (),
    tools: Iterable[str] = (),
    hooks_count: int = 0,
    auto_approve: bool = False,
    compaction_threshold: int | None = None,
    credentials: PlatformCredentialFactory | None = None,
) -> RuntimeSnapshot:
    """Project the layered config into the runtime state the client observes.

    The tools are the resolved Vibe catalogue used to derive the local Runtime's
    executable tool modes. ``skills`` and ``issues`` are supplied by the caller
    because they come from discovery and plugin resolution, not from the layered
    config. ``hooks_count`` is supplied by the caller because hook discovery
    happens outside the layered config. ``compaction_threshold`` is the active
    route's compiled one, which the client shows context use against; a caller
    that has not compiled the route yet leaves it unset to compile it here.
    Integration projections are filled by their owning adapters.
    """
    config = config_orchestrator.config
    active_model = config.get_active_model()
    selection = project_selection(agents)
    runtime_issues = [
        *issues,
        *(ConfigIssue(file="", message=warning) for warning in agents.restore_warnings),
    ]
    if auto_approve and not config.enable_auto_approve:
        runtime_issues.append(
            ConfigIssue(
                file="--auto-approve",
                message=(
                    "Auto-approve was requested (--auto-approve/--yolo) but the mode "
                    "is disabled (enable_auto_approve = false); approval prompts stay "
                    "on."
                ),
            )
        )
    if compaction_threshold is None:
        from vibe.app_server._completion_facts import compile_agent_compaction_threshold

        compaction_threshold = compile_agent_compaction_threshold(
            config.get_provider_for_model(active_model),
            active_model,
            credentials=credentials,
        )
    return RuntimeSnapshot(
        config=project_config_view(
            config,
            active_model_pinned=active_model_is_pinned(config_orchestrator),
            image_fallback=True,
            credentials=credentials,
        ),
        active_agent=selection.active,
        agents=selection.agents,
        active_approval_policy=selection.active_approval_policy,
        approval_policies=selection.approval_policies,
        skills=project_skill_summaries(skills),
        tools=[ToolSummary(name=name) for name in tools],
        stats=AgentStatsSnapshot(
            input_price_per_million=active_model.input_price,
            output_price_per_million=active_model.output_price,
            cached_input_price_per_million=active_model.cached_input_price,
        ),
        context_window=compaction_threshold,
        issues=runtime_issues,
        hooks_count=hooks_count,
        connectors=ConnectorCounts(),
        mcp=MCPState(),
        bypass_tool_permissions=_effective_bypass_tool_permissions(
            config, auto_approve
        ),
    )


_RUST_MODE_BY_PERMISSION: dict[ToolPermission, Literal["allow", "ask", "deny"]] = {
    ToolPermission.ALWAYS: "allow",
    ToolPermission.ASK: "ask",
    ToolPermission.NEVER: "deny",
}
# Strictest first. One Rust builtin can stand for several Vibe tools, and the
# single mode it gets has to hold for whichever of them the Runtime runs.
_PERMISSION_STRICTNESS: tuple[ToolPermission, ...] = (
    ToolPermission.NEVER,
    ToolPermission.ASK,
    ToolPermission.ALWAYS,
)


class ToolGate(StrEnum):
    """How a session approves a gated builtin tool call, resolved from the mode."""

    PROMPT = auto()
    BYPASS = auto()
    CLASSIFIER = auto()


def _rust_tool_modes(
    available_tools: set[str],
    permission_of: Callable[[str], ToolPermission],
    allowlist_of: Callable[[str], Sequence[str]],
    *,
    gate: ToolGate,
) -> dict[RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny", "classify"]]:
    """Map the effective Vibe tool catalogue onto Rust builtin approval modes.

    A builtin is denied when the catalogue offers no tool it stands for, so a
    ``config/write`` that removes every shell tool also stops the Runtime from
    running commands — but a platform that merely spells the shell differently
    does not.

    A present builtin takes the strictest Vibe permission across its sources.
    Following main's per-call model, a builtin that would ``allow`` is lowered to
    ``ask`` so the Host's permission resolver applies its rules (the ``.env``
    prompt, path/command denylists, allowlist grants) per call; ``BYPASS`` keeps
    ``allow`` and retires the resolver, except for a shell command's refusals
    that hold under bypass. ``never`` is raised to ``ask`` for the same reason
    when an allowlist is the exception to it (see ``_allowlist_exempts``).
    Under ``CLASSIFIER``
    (smart approve) every builtin that would ``ask`` becomes ``classify``: the
    classify gate runs the resolver first and only classifies its ``ask`` residue.
    ``classify`` rides the mutable adapter config, so switching modes flips it live.
    """
    from vibe.app_server._unified_permissions import RUST_BUILTIN_TOOL_SOURCES

    bypass_approval = gate is ToolGate.BYPASS
    configured: dict[RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny"]] = {}
    for builtin, sources in RUST_BUILTIN_TOOL_SOURCES.items():
        present = sources & available_tools
        if not present:
            configured[builtin] = "deny"
        elif bypass_approval:
            configured[builtin] = "allow"
        else:
            permissions = {permission_of(name) for name in present}
            strictest = next(
                permission
                for permission in _PERMISSION_STRICTNESS
                if permission in permissions
            )
            configured[builtin] = (
                "ask"
                if _allowlist_exempts(builtin, present, permission_of, allowlist_of)
                else _RUST_MODE_BY_PERMISSION[strictest]
            )

    # A builtin that would `allow` becomes `ask` so the per-call resolver applies
    # its rules; `deny`/`ask` stand.
    modes: dict[
        RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny", "classify"]
    ] = {
        builtin: "ask" if mode == "allow" and not bypass_approval else mode
        for builtin, mode in configured.items()
    }
    # Smart approve layers the classifier on the resolver: every builtin that would
    # `ask` becomes `classify`. The classify gate runs the resolver first, so
    # main's per-call rules still apply beneath it. `allow`/`deny` stand.
    if gate is ToolGate.CLASSIFIER:
        modes = {
            builtin: "classify" if mode == "ask" else mode
            for builtin, mode in modes.items()
        }
    return modes


def _rust_provided_tool_mode(
    gate: ToolGate,
) -> Literal["allow", "ask", "deny", "classify"]:
    """Mode gating provided/MCP tools, which have no per-name entry in tool_modes."""
    match gate:
        case ToolGate.PROMPT:
            return "ask"
        case ToolGate.CLASSIFIER:
            return "classify"
        case ToolGate.BYPASS:
            return "allow"


def rust_agent_tool_ceiling(
    available_tools: set[str],
    permission_of: Callable[[str], ToolPermission],
    overrides: Mapping[str, Any],
) -> dict[RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny"]]:
    # A ceiling, never a grant: the Runtime keeps the stricter of this and the mode
    # the parent holds, so the worst a wrong answer here does is deny a child
    # something it was allowed. ``allowlist``/``denylist`` are not carried as
    # patterns: they are per-call path and command policy, which the child's own
    # resolver answers under the profile's rules (``SubagentPermissions``).
    # ``_rust_tool_modes``' ``never``-plus-allowlist lift has no counterpart here.
    # Under an auto-approve parent the child's ``ask`` runs unasked, so the lift
    # would turn the refusal the profile asked for into an unattended write
    # anywhere.
    narrowed = _profile_tools(available_tools, overrides)
    per_tool = overrides.get("tools")
    per_tool = per_tool if isinstance(per_tool, Mapping) else {}

    def permission(name: str) -> ToolPermission:
        return _declared_permission(per_tool.get(name), name, permission_of)

    # The ceiling encodes what the profile *permits* (allow/ask/deny), not what
    # the session's approval mode would do. The Runtime takes the stricter of
    # this and the parent's mode, so ``allow`` here is safe: under PROMPT the
    # parent's ``ask`` is stricter and the resolver still runs; under BYPASS the
    # parent's ``allow`` lets the child bypass — the user's explicit choice, not
    # something a plugin profile can grant on its own. A ceiling never classifies.
    from vibe.app_server._unified_permissions import RUST_BUILTIN_TOOL_SOURCES

    ceiling: dict[RustRuntimeBuiltinToolName, Literal["allow", "ask", "deny"]] = {}
    for builtin, sources in RUST_BUILTIN_TOOL_SOURCES.items():
        present = sources & narrowed
        if not present:
            ceiling[builtin] = "deny"
        else:
            permissions = {permission(name) for name in present}
            strictest = next(
                perm for perm in _PERMISSION_STRICTNESS if perm in permissions
            )
            ceiling[builtin] = _RUST_MODE_BY_PERMISSION[strictest]

    return ceiling


def _profile_tools(available_tools: set[str], overrides: Mapping[str, Any]) -> set[str]:
    """The tools a profile leaves its child, before permissions are read."""
    enabled = _glob_patterns(overrides.get("enabled_tools"))
    disabled = _glob_patterns(overrides.get("disabled_tools"))
    return {
        name
        for name in available_tools
        if (not enabled or name_matches(name, enabled))
        and not (disabled and name_matches(name, disabled))
    }


def _declared_permission(
    entry: Any, name: str, permission_of: Callable[[str], ToolPermission]
) -> ToolPermission:
    declared = entry.get("permission") if isinstance(entry, Mapping) else None
    if not isinstance(declared, str):
        return permission_of(name)
    try:
        return ToolPermission(declared)
    except ValueError:
        return permission_of(name)


def _allowlist_exempts(
    builtin: RustRuntimeBuiltinToolName,
    present: AbstractSet[str],
    permission_of: Callable[[str], ToolPermission],
    allowlist_of: Callable[[str], Sequence[str]],
) -> bool:
    """Whether a ``never`` still has to reach the resolver instead of denying here.

    The Runtime's ``deny`` short-circuits the permission resolver, and the allowlist
    that excuses a call lives inside it, so collapsing ``never`` to ``deny`` turns
    "never, except these paths" into an absolute refusal. ``ask`` puts the resolver
    back in the path, and it denies everything the allowlist does not cover.
    """
    from vibe.app_server._unified_permissions import ALLOWLIST_EXEMPTED_BUILTINS

    if builtin not in ALLOWLIST_EXEMPTED_BUILTINS:
        return False
    return any(
        permission_of(name) is ToolPermission.NEVER and allowlist_of(name)
        for name in present
    )


def _glob_patterns(value: Any) -> list[str]:
    # Overrides come from plugin-authored TOML, so a malformed or blank entry
    # narrows nothing rather than failing the bind.
    if not isinstance(value, list):
        return []
    return non_blank_patterns(entry for entry in value if isinstance(entry, str))


def _project_session_mcp_server(server: SessionMCPServer) -> MCPServer:
    match server:
        case SessionMCPHttpServer(transport="http"):
            return MCPHttp(
                transport="http",
                name=server.name,
                url=server.url,
                auth=MCPStaticAuth(headers=server.headers),
            )
        case SessionMCPHttpServer(transport="streamable-http"):
            return MCPStreamableHttp(
                transport="streamable-http",
                name=server.name,
                url=server.url,
                auth=MCPStaticAuth(headers=server.headers),
            )
        case SessionMCPStdioServer():
            return MCPStdio(
                transport="stdio",
                name=server.name,
                # The session protocol already separates the executable from its args.
                command=[server.command],
                args=server.args,
                env=server.env,
                cwd=server.cwd,
            )
        case _:
            raise TypeError(f"Unsupported session MCP server: {type(server).__name__}")


def check_core_config(derivation: UnifiedRuntimeDerivation) -> None:
    """Raise what Core raises for a configuration it refuses to run.

    Config writes and org configs are checked here before they apply, on either
    runtime. So is a target Session's start, as its runtime starts only at its
    first command; a local Session's start runs Core itself.
    """
    from mistralai_vibe_local_harness import HarnessSession

    core = HarnessSession.create(
        derivation.core_config.model_dump_json(exclude_none=True), "[]"
    )
    core.close()


async def _accept_org_config(context: UnifiedSessionContext) -> None:
    """Check the org config a context was built under.

    Built is not enough: the Core must accept the config too, or the failure
    would only surface when the session starts, past every fallback. Raises
    when the Core rejects it.
    """
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings

    orchestrator = context.config_orchestrator
    if enforced_keys(orchestrator) and context.preflight is not None:
        await context.preflight(orchestrator.config, UnifiedSessionSettings())


def _session_config_overrides(options: SessionOptions) -> dict[str, object]:
    overrides: dict[str, object] = {}
    if options.enabled_tools is not None:
        overrides["enabled_tools"] = options.enabled_tools
    if options.disabled_tools:
        overrides["disabled_tools"] = options.disabled_tools
    if options.mcp_servers:
        overrides["mcp_servers"] = [
            _project_session_mcp_server(server).model_dump(
                mode="json", exclude_none=True
            )
            for server in options.mcp_servers
        ]
    return overrides
