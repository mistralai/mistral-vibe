//! Typed views of `RuntimeSnapshot` and `ConfigView` (app-server `protocol.py`, `config.py`).

use serde::Deserialize;
use serde_json::Value;

use super::{AgentSummary, ApprovalPolicySummary, SessionStats};

#[derive(Default, Deserialize)]
#[serde(default)]
struct Envelope {
    runtime: Option<RuntimeSnapshot>,
}

/// The fields the client reads; every one defaults (ADR 0014).
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
pub struct RuntimeSnapshot {
    pub config: Option<ConfigView>,
    pub stats: SessionStats,
    pub context_window: u64,
    #[serde(deserialize_with = "crate::utils::json::lenient")]
    pub issues: Vec<ConfigIssue>,
    /// `None` when the server sent no list.
    #[serde(deserialize_with = "crate::utils::json::lenient_opt")]
    pub agents: Option<Vec<AgentSummary>>,
    /// `None` when the server sent no list.
    #[serde(deserialize_with = "crate::utils::json::lenient_opt")]
    pub approval_policies: Option<Vec<ApprovalPolicySummary>>,
}

impl RuntimeSnapshot {
    /// The `runtime` of a `{runtime: {...}}` response, `None` when it carries none.
    pub fn read(response: &Value) -> Option<Self> {
        crate::utils::json::read::<Envelope>(response).runtime
    }

    /// The `runtime.config` of a `{runtime: {...}}` response.
    pub fn config(response: &Value) -> Option<ConfigView> {
        Self::read(response)?.config
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
pub struct ConfigIssue {
    #[serde(default)]
    pub file: String,
    pub message: String,
}

fn yes() -> bool {
    true
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigView {
    pub active_model: Option<ModelView>,
    #[serde(default)]
    pub active_model_pinned: bool,
    pub images_supported: Option<bool>,
    #[serde(default)]
    pub default_model_alias: String,
    pub default_agent: Option<String>,
    pub default_approval_policy: Option<String>,
    pub theme: Option<String>,
    pub log_level: Option<String>,
    #[serde(default)]
    pub disable_welcome_banner_animation: bool,
    /// Older app servers do not send it: the selection keeps animating (ADR 0014).
    #[serde(default)]
    pub disable_selection_animation: bool,
    #[serde(default = "yes")]
    pub cursor_blink: bool,
    #[serde(default = "yes")]
    pub show_dangerous_directory_warning: bool,
    #[serde(default = "yes")]
    pub autocopy_to_clipboard: bool,
    #[serde(default = "yes")]
    pub enable_mouse_capture: bool,
    /// Absent on an older server: the prompt stays pinned, per ADR 0014.
    #[serde(default = "yes")]
    pub enable_sticky_prompt: bool,
    /// Absent on an older server: user hints stay on, per ADR 0014.
    #[serde(default = "yes")]
    pub enable_user_hints: bool,
    /// Absent on an older server: every turn keeps its details shown, per ADR 0014.
    #[serde(default)]
    pub collapse_turn_details: bool,
    /// Absent on an older server: completion stays on, per ADR 0014.
    #[serde(default = "yes")]
    pub enable_file_autocomplete: bool,
    #[serde(default = "yes")]
    pub file_watcher_for_autocomplete: bool,
    #[serde(default = "yes")]
    pub ask_confirmation_on_exit: bool,
    #[serde(default)]
    pub vim_keybindings: bool,
    pub voice_mode_enabled: Option<bool>,
    #[serde(default)]
    pub narrator_enabled: bool,
    #[serde(default = "yes")]
    pub show_thinking_nodes: bool,
    #[serde(default = "yes")]
    pub show_subagent_status_list: bool,
    #[serde(default = "yes")]
    pub enable_update_checks: bool,
    #[serde(default = "yes")]
    pub enable_notifications: bool,
    #[serde(default)]
    pub enable_system_trust_store: bool,
    #[serde(default = "yes")]
    pub experimental_enable_tab_status: bool,
    #[serde(default)]
    pub enable_pr_monitoring: bool,
    #[serde(default)]
    pub experimental_enable_sandbox: bool,
    /// GrowthBook `vibe_storage_usage`; absent on an older server: off.
    #[serde(default)]
    pub experimental_enable_storage_usage: bool,
    /// The organization's or the user's `experimental_shared_app_server`,
    /// else GrowthBook `vibe_cli_shared_app_server`'s, cached for the next
    /// launches; absent on an older server: off.
    #[serde(default)]
    pub experimental_shared_app_server: bool,
    /// Whether the organization's config set it, so the CLI's variable
    /// cannot override it; absent on an older server: not enforced.
    #[serde(default)]
    pub experimental_shared_app_server_enforced: bool,
    /// Telemetry on and a deployment that is not self-hosted. Absent on an
    /// older server: stay silent rather than assume consent.
    #[serde(default)]
    pub crash_reports_enabled: bool,
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    pub models: Vec<ModelView>,
    pub transcription: Option<AudioView>,
    pub speech: Option<AudioView>,
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    pub validation_warnings: Vec<String>,
}

impl Default for ConfigView {
    fn default() -> Self {
        Self::deserialize(&serde_json::json!({})).expect("every field defaults")
    }
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
pub struct ModelView {
    pub alias: String,
    pub display_name: Option<String>,
    pub thinking: Option<String>,
    pub supports_images: Option<bool>,
    #[serde(deserialize_with = "crate::utils::json::lenient")]
    pub thinking_levels: Vec<String>,
    /// What the user's plan lacks to run the model; the picker lists such a
    /// model under "Upgrade to use" and never picks it.
    pub requires: Option<Value>,
    /// The provider key Vibe cannot resolve; absent on an older server (ADR 0014).
    pub missing_api_key: Option<MissingApiKey>,
    /// The model has configured prices, so a goal can have a cost budget.
    /// Absent on an older server, which has no cost budget either (ADR 0014).
    pub cost_budget_available: bool,
}

/// A model's unresolved provider key: the provider `setup/store-credential` names and its env var.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MissingApiKey {
    pub provider: String,
    pub env_var: String,
}

/// `TranscriptionConfigView` or `SpeechConfigView`: a model and its provider.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct AudioView {
    pub model: AudioModelView,
    pub provider: AudioProviderView,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
pub struct AudioModelView {
    pub name: Option<String>,
    pub voice: Option<String>,
    pub response_format: Option<String>,
    pub sample_rate: Option<u32>,
    pub encoding: Option<String>,
    pub target_streaming_delay_ms: Option<u64>,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
pub struct AudioProviderView {
    pub api_base: Option<String>,
    pub api_key_env_var: String,
}
