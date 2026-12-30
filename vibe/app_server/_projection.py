from __future__ import annotations

from collections.abc import Iterable, Sequence
import hashlib
from typing import TYPE_CHECKING, Literal, NamedTuple

if TYPE_CHECKING:
    from vibe.core.platform_auth import PlatformCredentialFactory

from vibe.app_server._goal_cost import ModelRates
from vibe.app_server._skill_toggles import SkillToggles
from vibe.app_server.config import (
    AudioProviderView,
    ConfigView,
    MissingApiKeyView,
    ModelConfigView,
    ModelRequirementView,
    ModelSource,
    SpeechConfigView,
    TranscribeModelConfigView,
    TranscriptionConfigView,
    TTSModelConfigView,
)
from vibe.app_server.models import (
    AgentSummary,
    ApprovalPolicySummary,
    DebugLogEntry,
    DebugLogPage,
    SkillSummary,
)
from vibe.config_values import ThinkingLevel
from vibe.core.agents import AgentManager, AgentProfile
from vibe.core.config import (
    ModelConfig,
    TranscribeClient,
    TranscribeModelConfig,
    TranscribeProviderConfig,
    TTSClient,
    TTSModelConfig,
    TTSProviderConfig,
    VibeConfigSchema,
)
from vibe.core.config._self_hosted import crash_reports_allowed
from vibe.core.config._user_config_only import SHARED_APP_SERVER_KEY
from vibe.core.config.layers.admin import ENFORCED_LAYERS, AdminConfigLayer
from vibe.core.config.layers.agent_profile import AgentProfileLayer
from vibe.core.config.layers.default import DefaultConfigLayer
from vibe.core.config.layers.environment import EnvironmentLayer
from vibe.core.config.layers.managed import LocalManagedConfigLayer
from vibe.core.config.layers.model_catalog import ModelCatalogLayer
from vibe.core.config.layers.overrides import OverridesLayer
from vibe.core.config.layers.project import ProjectConfigLayer
from vibe.core.config.layers.user import SuppliedUserConfigLayer, UserConfigLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.log_reader import PaginatedLogs
from vibe.core.skills.models import InstalledSkill, SkillInfo, SkillScope, SkillSource
from vibe.core.types import Backend
from vibe.utils.api_keys import keyring_read_problem, resolve_api_key


class Selection(NamedTuple):
    active: AgentSummary
    agents: list[AgentSummary]
    active_approval_policy: ApprovalPolicySummary
    approval_policies: list[ApprovalPolicySummary]


class _RouteFacts(NamedTuple):
    compaction_threshold: int | None
    thinking: ThinkingLevel
    thinking_levels: list[ThinkingLevel]
    threshold_warning: str | None = None


# Model picker display priority, each layer with the group it lists models
# under: org-curated sources first, the user's own last. Display only -- which
# layer's values win is the merge's call.
_MODEL_SOURCES: tuple[tuple[str, ModelSource], ...] = (
    (AdminConfigLayer.NAME, "admin"),
    (LocalManagedConfigLayer.NAME, "admin"),
    (ModelCatalogLayer.NAME, "catalog"),
    (ProjectConfigLayer.NAME, "project"),
    (AgentProfileLayer.NAME, "project"),
    (EnvironmentLayer.NAME, "project"),
    (OverridesLayer.NAME, "project"),
    (UserConfigLayer.NAME, "local"),
    # Stands in for the user file when an embedding host supplies the config.
    (SuppliedUserConfigLayer.NAME, "local"),
    (DefaultConfigLayer.NAME, "local"),
)


def project_config_view(
    config: VibeConfigSchema,
    *,
    active_model_pinned: bool = False,
    awaiting_experiment_model: bool = False,
    # Whether the caller's backend can show a blind model a description in
    # place of the pixels. Only the Unified one can, so the legacy projection
    # keeps reporting the active model's own vision.
    image_fallback: bool = False,
    credentials: PlatformCredentialFactory | None = None,
) -> ConfigView:
    transcribe_model = config.get_active_transcribe_model()
    tts_model = config.get_active_tts_model()
    active_model = config.get_active_model()
    # Only a describer makes the promise good: without one a blind model gets
    # ``[Image]`` in place of the pixels, so the send is refused instead.
    describable = image_fallback and config.get_vision_fallback_model() is not None
    sources = _model_sources(config)
    available = config.available_models()
    # Grouped by source; a model no known layer defines keeps its place, last.
    models = [available[alias] for alias in sources if alias in available]
    models += [model for alias, model in available.items() if alias not in sources]
    active_facts = _route_facts(config, active_model, credentials=credentials)
    return ConfigView(
        active_model=_project_model_config(
            active_model,
            image_fallback=image_fallback,
            source=sources.get(active_model.alias),
            route_facts=active_facts,
            missing_api_key=_missing_api_key(config, active_model),
        ),
        active_model_pinned=active_model_pinned,
        images_supported=active_model.supports_images or describable,
        awaiting_experiment_model=awaiting_experiment_model,
        # The configured default, never the active model: clients render it as
        # the "Default (currently X)" hint, which must stay stable while a pin
        # is in effect.
        default_model_alias=config.resolve_default_model_alias(),
        default_agent=config.default_agent,
        default_approval_policy=config.default_approval_policy,
        theme=config.theme,
        log_level=config.log_level,
        disable_welcome_banner_animation=config.disable_welcome_banner_animation,
        disable_selection_animation=config.disable_selection_animation,
        cursor_blink=config.cursor_blink,
        vim_keybindings=config.vim_keybindings,
        show_dangerous_directory_warning=config.show_dangerous_directory_warning,
        autocopy_to_clipboard=config.autocopy_to_clipboard,
        enable_mouse_capture=config.enable_mouse_capture,
        enable_sticky_prompt=config.enable_sticky_prompt,
        enable_user_hints=config.enable_user_hints,
        collapse_turn_details=config.collapse_turn_details,
        enable_file_autocomplete=config.enable_file_autocomplete,
        file_watcher_for_autocomplete=config.file_watcher_for_autocomplete,
        ask_confirmation_on_exit=config.ask_confirmation_on_exit,
        voice_mode_enabled=config.voice_mode_enabled,
        narrator_enabled=config.narrator_enabled,
        show_thinking_nodes=config.show_thinking_nodes,
        show_subagent_status_list=config.show_subagent_status_list,
        worktree_limit=config.worktree_limit,
        auto_worktree=config.auto_worktree,
        enable_update_checks=config.enable_update_checks,
        enable_notifications=config.enable_notifications,
        enable_system_trust_store=config.enable_system_trust_store,
        experimental_enable_tab_status=config.experimental_enable_tab_status,
        crash_reports_enabled=crash_reports_allowed(config),
        experimental_enable_registry_skills=config.experimental_enable_registry_skills,
        enable_pr_monitoring=config.enable_pr_monitoring,
        experimental_enable_sandbox=config.experimental_enable_sandbox,
        experimental_enable_storage_usage=config.experimental_enable_storage_usage,
        experimental_shared_app_server=config.experimental_shared_app_server,
        experimental_shared_app_server_enforced=(
            config.origin_of(SHARED_APP_SERVER_KEY) in ENFORCED_LAYERS
        ),
        models=[
            _project_model_config(
                model,
                image_fallback=image_fallback,
                source=sources.get(model.alias),
                route_facts=active_facts
                if model == active_model
                else _route_facts(config, model, credentials=credentials),
                missing_api_key=_missing_api_key(config, model),
            )
            for model in models
        ],
        transcribe_models=[model.alias for model in config.transcribe_models],
        tts_models=[model.alias for model in config.tts_models],
        transcription=TranscriptionConfigView(
            model=_project_transcribe_model(transcribe_model),
            provider=_project_transcribe_provider(
                config.get_transcribe_provider_for_model(transcribe_model)
            ),
        ),
        speech=SpeechConfigView(
            model=_project_tts_model(tts_model),
            provider=_project_tts_provider(
                config.get_tts_provider_for_model(tts_model)
            ),
        ),
        validation_warnings=[
            *config.validation_warnings,
            *filter(None, [active_facts.threshold_warning]),
        ],
    )


def _project_audio_client(client: TranscribeClient | TTSClient) -> Literal["mistral"]:
    match client:
        case TranscribeClient.MISTRAL | TTSClient.MISTRAL:
            return "mistral"
    raise ValueError(f"Unsupported audio client: {client}")


def _model_sources(config: VibeConfigSchema) -> dict[str, ModelSource]:
    """Each model alias's group, from the highest-priority layer defining it.

    The keys come in picker order: walking the layers by priority, an alias
    first appears under its highest defining layer, in that layer's own order
    (the catalog's order for the catalog group). A layer that only adjusts a
    model, such as a thinking level a pick writes for the session, defines
    nothing and never moves it.
    """
    defined = config.defined_entries_by_layer("models")
    sources: dict[str, ModelSource] = {}
    for layer, source in _MODEL_SOURCES:
        for alias in defined.get(layer, ()):
            sources.setdefault(alias, source)
    return sources


def offered_levels(
    config: VibeConfigSchema,
    model: ModelConfig,
    *,
    credentials: PlatformCredentialFactory | None = None,
) -> list[ThinkingLevel]:
    return _route_facts(config, model, credentials=credentials).thinking_levels


def _route_facts(
    config: VibeConfigSchema,
    model: ModelConfig,
    *,
    credentials: PlatformCredentialFactory | None = None,
) -> _RouteFacts:
    """Where ``model`` compacts, unset thresholds included, the thinking level
    it runs, the levels a picker offers, and the warning when its threshold
    was fitted into its window.

    Clients show context usage against the threshold, so an unset one reports
    the model's default rather than nothing. The level shown is the one the
    session runs, always among the offered ones. A model whose settings no
    profile can hold reports its configured values: opening a session with it
    says why.
    """
    from vibe.app_server._completion_facts import (
        ModelFactsError,
        compile_agent_route_facts,
    )

    try:
        facts = compile_agent_route_facts(
            config.get_provider_for_model(model), model, credentials=credentials
        )
    except (ModelFactsError, ValueError):
        thinking = model.route_thinking or model.thinking
        levels = list(model.thinking_levels)
        if thinking not in levels:
            levels.append(thinking)
        return _RouteFacts(model.auto_compact_threshold, thinking, levels)
    return _RouteFacts(
        facts.compaction_threshold,
        facts.thinking,
        list(facts.thinking_levels),
        facts.threshold_warning,
    )


def _project_model_config(
    model: ModelConfig,
    *,
    image_fallback: bool,
    source: ModelSource | None,
    route_facts: _RouteFacts,
    missing_api_key: MissingApiKeyView | None = None,
) -> ModelConfigView:
    compaction_threshold, thinking, thinking_levels, _ = route_facts
    image_delivery: Literal["native", "resource_link"] | None = None
    if model.supports_images:
        image_delivery = "native"
    elif image_fallback:
        image_delivery = "resource_link"
    return ModelConfigView(
        name=model.name,
        alias=model.alias,
        thinking=thinking,
        supports_images=model.supports_images is True,
        display_name=model.display_name or model.alias,
        max_context_length=model.max_context_length,
        auto_compact_threshold=compaction_threshold,
        image_delivery=image_delivery,
        thinking_levels=thinking_levels,
        source=source,
        requires=(
            None
            if model.requires is None
            else ModelRequirementView(kind=model.requires.kind)
        ),
        missing_api_key=missing_api_key,
        cost_budget_available=ModelRates.of(model).priced,
    )


def _missing_api_key(
    config: VibeConfigSchema, model: ModelConfig
) -> MissingApiKeyView | None:
    try:
        provider = config.get_provider_for_model(model)
    except ValueError:
        return None
    # A typed key would not fix a provider whose calls send something else:
    # the Mistral connection's credential (a sign-in or the onboarding key), a
    # Google token Vertex mints, or a credential command's output.
    if (
        provider.backend == Backend.MISTRAL
        or provider.uses_vertex
        or provider.uses_credential_command
    ):
        return None
    env_var = provider.api_key_env_var
    if not env_var or resolve_api_key(env_var) is not None:
        return None
    # A keyring that failed to answer, or has not answered yet, may hold the
    # key: the turn error asks to unlock it, and a prompt would only store a
    # second copy.
    if keyring_read_problem(env_var) is not None:
        return None
    return MissingApiKeyView(provider=provider.name, env_var=env_var)


def _project_transcribe_model(
    model: TranscribeModelConfig,
) -> TranscribeModelConfigView:
    return TranscribeModelConfigView(
        name=model.name,
        sample_rate=model.sample_rate,
        encoding=model.encoding,
        language=model.language,
        target_streaming_delay_ms=model.target_streaming_delay_ms,
    )


def _project_transcribe_provider(
    provider: TranscribeProviderConfig,
) -> AudioProviderView:
    return AudioProviderView(
        api_base=provider.api_base,
        api_key_env_var=provider.api_key_env_var,
        client=_project_audio_client(provider.client),
    )


def _project_tts_model(model: TTSModelConfig) -> TTSModelConfigView:
    return TTSModelConfigView(
        name=model.name, voice=model.voice, response_format=model.response_format
    )


def _project_tts_provider(provider: TTSProviderConfig) -> AudioProviderView:
    return AudioProviderView(
        api_base=provider.api_base,
        api_key_env_var=provider.api_key_env_var,
        client=_project_audio_client(provider.client),
    )


def project_selection(agents: AgentManager) -> Selection:
    """The session's agent and policy with the ones it may switch to.

    Subagents stay listed: clients tell them apart by ``agent_type``.
    """
    return Selection(
        active=project_agent_summary(agents.active_agent),
        agents=[
            project_agent_summary(profile)
            for profile in agents.available_agents.values()
        ],
        active_approval_policy=project_policy_summary(agents.active_policy),
        approval_policies=[
            project_policy_summary(agents.available_policies[name])
            for name in agents.get_policy_order()
        ],
    )


def project_skill_summaries(skills: Iterable[SkillInfo]) -> list[SkillSummary]:
    return [_skill_summary(skill) for skill in skills]


def _skill_summary(
    skill: SkillInfo, *, enabled: bool = True, locked: bool = False, active: bool = True
) -> SkillSummary:
    return SkillSummary.model_validate({
        "name": skill.name,
        "description": skill.description,
        "prompt": skill.prompt,
        "user_invocable": skill.user_invocable,
        "source": skill.source.value,
        "scope": skill.scope.value,
        "registry": skill.registry.model_dump() if skill.registry else None,
        "enabled": enabled,
        "locked": locked,
        "active": active,
    })


def writable_disabled_skills(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
) -> Sequence[str] | None:
    """The writable layer's own ``disabled_skills``, or None when unavailable."""
    return writable_list_field(orchestrator, "disabled_skills")


def writable_list_field(
    orchestrator: ConfigOrchestrator[VibeConfigSchema], field: str
) -> Sequence[str] | None:
    """The writable layer's own value of a concat-merged list, or None when unavailable.

    Such a list's effective value is every layer at once, while a toggle can
    only add to or remove from the writable one. Reads the cached layer rather
    than loading, to stay usable from sync projection.
    """
    try:
        layer = orchestrator.get_layer(orchestrator.writable_layer_name)
    except KeyError:
        return None
    data = layer.cached_data
    if data is None:
        return None
    names = getattr(data, field, None)
    return list(names) if names else []


def project_installed_skill_summaries(
    skills: Iterable[InstalledSkill],
    config: VibeConfigSchema,
    user_disabled: Sequence[str] | None = None,
) -> list[SkillSummary]:
    """Browser rows for *skills*, marked against the config's skill filters.

    ``enabled`` is whether the agent loads the skill. ``locked`` is whether the
    browser can change that, and the two are independent: a skill can be
    enabled and locked, or disabled and locked.

    ``user_disabled`` is the writable layer's own ``disabled_skills``.
    ``disabled_skills`` concatenates across layers, so a name a project or admin
    layer disabled cannot be re-enabled by rewriting the writable one; without
    it a row offers a toggle that silently does nothing. Omitting the argument
    assumes a single layer.

    Plugin skills are locked: they come from an installed plugin and are managed
    through ``/plugins``, not by this config. So is a skill picked for the session:
    a toggle would disable its name for every later session.

    ``active`` is whether the agent resolves the skill's name to it. A pin that
    another skill of the same name shadows is still listed, so it can be managed.
    """
    disabled = config.disabled_skills
    toggles = SkillToggles(
        allowed=config.enabled_skills,
        disabled=disabled,
        own=list(disabled if user_disabled is None else user_disabled),
    )

    def _enabled(info: SkillInfo) -> bool:
        return info.source is SkillSource.PLUGIN or toggles.enabled(info.name)

    def _locked(info: SkillInfo) -> bool:
        return (
            info.source is SkillSource.PLUGIN
            or info.scope is SkillScope.SESSION
            or toggles.locked(info.name)
        )

    return [
        _skill_summary(
            skill.info,
            enabled=_enabled(skill.info),
            locked=_locked(skill.info),
            active=skill.active,
        ).model_copy(update=_file_of(skill.info))
        for skill in skills
    ]


def _file_of(skill: SkillInfo) -> dict[str, object]:
    """A local skill's file as its root lists it, so a delete names the link of a
    linked folder, never the folder it points at.
    """
    entry = skill.entry_path
    if entry is not None:
        folder = entry.parent
        return {
            "path": str(entry),
            "linked": folder.is_symlink() or folder.is_junction(),
        }
    path = skill.skill_path
    return {"path": None if path is None else str(path), "linked": False}


def project_debug_logs(logs: PaginatedLogs) -> DebugLogPage:
    return DebugLogPage(
        entries=[
            DebugLogEntry(
                id=hashlib.sha1(
                    entry.raw_line.encode("utf-8"), usedforsecurity=False
                ).hexdigest(),
                timestamp=entry.timestamp,
                ppid=entry.ppid,
                pid=entry.pid,
                level=entry.level,
                message=entry.message,
                raw_line=entry.raw_line,
            )
            for entry in logs.entries
        ],
        has_more=logs.has_more,
        cursor=logs.cursor,
    )


def project_agent_summary(profile: AgentProfile) -> AgentSummary:
    return AgentSummary(
        name=profile.name,
        display_name=profile.display_name,
        description=profile.description,
        agent_type=profile.agent_type,
    )


def project_policy_summary(profile: AgentProfile) -> ApprovalPolicySummary:
    return ApprovalPolicySummary(
        name=profile.name,
        display_name=profile.display_name,
        description=profile.description,
        safety=profile.safety,
    )
