from __future__ import annotations

from typing import Literal

from pydantic import Field

from vibe.app_server._model import ProtocolModel
from vibe.config_values import (
    DEFAULT_THINKING_LEVELS as DEFAULT_THINKING_LEVELS,
    THINKING_LEVELS as THINKING_LEVELS,
    AudioClient,
    SpeechOutputFormat,
    ThinkingLevel as ThinkingLevel,
    TranscriptionEncoding,
)

# Where a model comes from, as the pickers group it: `project` covers project
# config, agent profile, env and session overrides; `local` the user config and
# built-ins.
ModelSource = Literal["admin", "catalog", "project", "local"]


class ModelRequirementView(ProtocolModel):
    # The model catalog's ``requires`` shape; the only kind a client is shown.
    kind: Literal["higher_plan"]


class MissingApiKeyView(ProtocolModel):
    # The provider to name in `setup/store-credential`, and the variable the
    # key is stored under.
    provider: str
    env_var: str


class ModelConfigView(ProtocolModel):
    name: str
    alias: str
    thinking: ThinkingLevel
    supports_images: bool
    display_name: str
    # None when the model's window is unknown; defaulted so older clients
    # tolerate the field's absence (ADR 0014).
    max_context_length: int | None = None
    auto_compact_threshold: int | None = None
    # The levels the active model offers; defaulted so a client against an
    # older server still renders the five (ADR 0014).
    thinking_levels: list[ThinkingLevel] = Field(
        default_factory=lambda: list(DEFAULT_THINKING_LEVELS)
    )
    # Expected delivery of file-backed images; None means the runtime has not
    # advertised a delivery mode. Native model support alone is not a fallback policy.
    image_delivery: Literal["native", "resource_link"] | None = None
    # The group the model is listed under, from the highest-priority layer that
    # defines it; None from an older server (ADR 0014) or when no known layer
    # defines it.
    source: ModelSource | None = None
    # Set when the user's plan cannot run the model: listed so the picker can
    # upsell it, but a turn on it is refused. None from an older server (ADR 0014).
    requires: ModelRequirementView | None = None
    # Set while the model's provider key cannot be resolved: the picker asks
    # for it before switching. None from an older server (ADR 0014).
    missing_api_key: MissingApiKeyView | None = None
    # Whether a goal on this model can take a cost budget: the model has a
    # configured price, the rule ``goal/set`` enforces. Absent from an older
    # server, which also has no cost budget (ADR 0014): clients read it as false.
    cost_budget_available: bool = False


class TranscribeModelConfigView(ProtocolModel):
    name: str
    sample_rate: int
    encoding: TranscriptionEncoding
    language: str
    target_streaming_delay_ms: int


class AudioProviderView(ProtocolModel):
    api_base: str
    api_key_env_var: str
    client: AudioClient


class TranscriptionConfigView(ProtocolModel):
    model: TranscribeModelConfigView
    provider: AudioProviderView


class TTSModelConfigView(ProtocolModel):
    name: str
    voice: str
    response_format: SpeechOutputFormat


class SpeechConfigView(ProtocolModel):
    model: TTSModelConfigView
    provider: AudioProviderView


class ProxySettingsView(ProtocolModel):
    values: dict[str, str | None]
    descriptions: dict[str, str]


class ConfigView(ProtocolModel):
    active_model: ModelConfigView
    # Whether the user has pinned a specific model, vs. the "default" (unpinned)
    active_model_pinned: bool
    # Wider than `active_model.supports_images`, which stays a per-model fact:
    # the backend may be able to show a model without vision something other
    # than the pixels.
    images_supported: bool = False
    # Cold-cache first launch
    awaiting_experiment_model: bool = False
    default_model_alias: str
    default_agent: str = "default"
    default_approval_policy: str = "accept-edits"
    theme: str
    log_level: str | None
    disable_welcome_banner_animation: bool
    # Preserve the copy animation when reading an older app-server response (ADR 0014).
    disable_selection_animation: bool = False
    # Preserve blinking when reading an older app-server response (ADR 0014).
    cursor_blink: bool = True
    # Preserve the plain input when reading an older app-server response (ADR 0014).
    vim_keybindings: bool = False
    # Preserve the warning when reading an older app-server response (ADR 0014).
    show_dangerous_directory_warning: bool = True
    autocopy_to_clipboard: bool
    # Preserve mouse capture when reading an older app-server response (ADR 0014).
    enable_mouse_capture: bool = True
    # Preserve the pinned prompt when reading an older app-server response (ADR 0014).
    enable_sticky_prompt: bool = True
    # Preserve user tips when reading an older app-server response (ADR 0014).
    enable_user_hints: bool = True
    # Keep every turn's details shown when reading an older app-server response (ADR 0014).
    collapse_turn_details: bool = False
    # Preserve @ file completion when reading an older app-server response (ADR 0014).
    enable_file_autocomplete: bool = True
    file_watcher_for_autocomplete: bool
    ask_confirmation_on_exit: bool
    voice_mode_enabled: bool
    narrator_enabled: bool
    show_thinking_nodes: bool
    show_subagent_status_list: bool
    worktree_limit: int
    # Preserve the checkout placement when reading an older app-server
    # response (ADR 0014).
    auto_worktree: bool = False
    enable_update_checks: bool
    enable_notifications: bool
    # ADR 0015: the outbound TLS trust policy the Rust client's update
    # gateway applies; the server keeps its own copy for MCP/connector TLS.
    enable_system_trust_store: bool = False
    experimental_enable_tab_status: bool
    # The Rust client's crash-reporter gate: telemetry on and a deployment that
    # is not self-hosted. Datalake events stay server-gated.
    crash_reports_enabled: bool = False
    experimental_enable_registry_skills: bool = False
    enable_pr_monitoring: bool = True
    experimental_enable_sandbox: bool = False
    # Hides or shows the storage UI only: storage/usage/* answer either way.
    experimental_enable_storage_usage: bool = False
    # The organization's or the user's choice, else the GrowthBook rollout's,
    # which the Rust client caches for its next launches;
    # VIBE_EXPERIMENTAL_SHARED_APP_SERVER is the client's own and never
    # reaches it. Absent from an older server: off.
    experimental_shared_app_server: bool = False
    # Whether the organization's config set it: the client then ignores
    # VIBE_EXPERIMENTAL_SHARED_APP_SERVER, as the admin layer wins over the
    # environment for every other setting.
    experimental_shared_app_server_enforced: bool = False
    models: list[ModelConfigView]
    transcribe_models: list[str]
    tts_models: list[str]
    transcription: TranscriptionConfigView
    speech: SpeechConfigView
    validation_warnings: list[str]

    def model_display_name(self, alias: str) -> str:
        """User-facing name for a configured alias, or the alias when unknown."""
        return next(
            (model.display_name for model in self.models if model.alias == alias), alias
        )

    @property
    def default_model_display_name(self) -> str:
        return self.model_display_name(self.default_model_alias)
