//! The wizard's `setup/*` RPC calls (app-server `_setup.py`): the
//! client's ONLY persistence channel — `status` seeds the wizard,
//! `store-credential` saves the key, `submit-choices` lands the provider,
//! base URLs, and theme. No local fallback exists when these are absent
//! (ADR 0016): an old server fails the wizard with a clear error.

use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::server::{method, Client, RpcError};

/// The onboarding surface of a resolved provider (`SetupProviderView`): the
/// six editable fields the wizard reads and mutates, sent back on completion,
/// plus the read-only server-computed `allow_mistral_api_key_setup` flag. The
/// wire is camelCase (`serialize_by_alias`, `to_camel`) — the Rust names
/// stay snake.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProviderView {
    pub name: String,
    pub api_base: String,
    #[serde(default)]
    pub api_key_env_var: String,
    #[serde(default)]
    pub browser_auth_base_url: Option<String>,
    #[serde(default)]
    pub browser_auth_api_base_url: Option<String>,
    #[serde(default)]
    pub browser_auth_allow_origin_rewrite: bool,
    /// Server-computed per-provider flag from `setup/status`: omitted on
    /// `setup/submit-choices` so older servers never reject an unknown field.
    #[serde(default, skip_serializing)]
    pub allow_mistral_api_key_setup: Option<bool>,
}

/// `setup/status`'s params: the wizard names the provider the failed
/// session used; absent means the server's own active provider.
#[derive(Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct StatusParams<'a> {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<&'a str>,
}

/// Server-resolved OIDC flow (`SetupStatus.oidcFlow`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum OidcFlow {
    Browser,
    Device,
    #[serde(other)]
    Unknown,
}

/// The wizard seed (`SetupStatusResponse`): the server's fully-resolved view.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SetupStatus {
    pub provider: ProviderView,
    pub console_base_url: String,
    pub vibe_base_url: String,
    pub theme: String,
    /// The server's browser-sign-in answer, which also weighs the
    /// provider's backend — not a URL-presence guess.
    pub supports_browser_sign_in: bool,
    pub has_api_key: bool,
    #[serde(default, skip_serializing_if = "is_false")]
    pub oidc_enabled: bool,
    /// Server-resolved OIDC flow (`"browser"` or `"device"`) when OIDC is
    /// enabled; absent when OIDC is disabled or on older servers.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub oidc_flow: Option<OidcFlow>,
    /// Whether storing a Mistral API key via `setup/store-credential` is
    /// permitted under the server's auth mechanism and OIDC configuration:
    /// absent when OIDC has no client registration or on older servers (where
    /// `oidc_enabled` decides), `Some(true)`/`Some(false)` otherwise.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub allow_mistral_api_key_setup: Option<bool>,
    /// The server-resolved TLS trust flag (ADR 0015): the fully-resolved
    /// effective config, not just env var and user config.toml.
    #[serde(default)]
    pub enable_system_trust_store: bool,
    /// The administrator-pinned console URL (`VIBE_CUSTOM_CONSOLE_URL`), when
    /// the server resolved one: the wizard locks its sign-in domain to it.
    #[serde(default)]
    pub pinned_console_url: Option<String>,
    /// The provider's sign-in URLs come from `console_base_url`, not from
    /// the config.
    #[serde(default, skip_serializing_if = "is_false")]
    pub sign_in_urls_derived: bool,
    /// The Mistral provider `--setup` also offers when `provider` has no
    /// browser sign-in.
    #[serde(default)]
    pub mistral_provider: Option<ProviderView>,
    /// `sign_in_urls_derived` for `mistral_provider`.
    #[serde(default, skip_serializing_if = "is_false")]
    pub mistral_sign_in_urls_derived: bool,
    /// The credential source in use, as `/status` reports it: `process_env`
    /// means a key the wizard saves is shadowed by the shell.
    #[serde(default)]
    pub active_credential_source: Option<String>,
    /// The offered Mistral provider's own source: the wizard warns for the
    /// provider the user picks, never the seeded one's.
    #[serde(default)]
    pub mistral_active_credential_source: Option<String>,
}

/// `setup/store-credential`'s outcome, the server's key-persist contract
/// (`SetupStoreCredentialResponse`: the `outcome` tag plus `detail`).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(tag = "outcome", rename_all = "snake_case")]
pub enum StoreOutcome {
    /// The key is stored (keyring or `.env`), and the server's own process
    /// env carries it — the reused child's session authenticates.
    Completed {
        #[serde(default, rename = "cliAuthMechanism")]
        cli_auth_mechanism: Option<String>,
        /// The shell exports this very key, so its copy shadows nothing.
        /// Absent from an older server, which leaves the warning on.
        #[serde(default, rename = "sameAsProcessEnv")]
        same_as_process_env: bool,
    },
    /// The derived env var name is empty or invalid; nothing was saved
    /// (`env_var_error` — exit 1). `detail` carries the env var name.
    EnvVarError {
        #[serde(default)]
        detail: String,
    },
    /// Neither the keyring nor the `.env` fallback could store it, so the
    /// key lives only in the server process's memory for this run
    /// (`save_error` — warning, then continue). `detail` carries the error.
    SaveError {
        #[serde(default)]
        detail: String,
    },
}

/// `setup/submit-choices`'s outcome (`SetupSubmitChoicesResponse`: the
/// `outcome` tag plus `failures`).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(tag = "outcome", rename_all = "snake_case")]
pub enum SubmitOutcome {
    Completed,
    /// A provider/URL/theme field failed to persist
    /// (`provider_config_error` — warning, then continue).
    ProviderConfigError {
        #[serde(default)]
        failures: Vec<String>,
    },
}

/// The wizard's `setup/submit-choices` fields; absent means "keep the
/// config" (the server upserts only on its own drift check).
#[derive(Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SubmitChoices {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<ProviderView>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub console_base_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub vibe_base_url: Option<String>,
    /// Present only when a theme was selected; presence is the write signal.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub theme: Option<String>,
}

/// `setup/store-credential`'s params (`SetupStoreCredentialParams`):
/// `provider` is a single word, the others ride the camelCase wire. `cwd`
/// names a session's folder, so the server resolves the provider against
/// that session's config; `None` (the wizard) uses its own and is left off
/// the wire, since an older server's strict params reject an unknown field.
#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct StoreCredential<'a> {
    pub provider: &'a str,
    pub api_key: &'a str,
    pub custom_domain: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cwd: Option<&'a str>,
}

/// A `setup/*` call failure: `Unavailable` is the old-server skew (the
/// method family is absent) and never falls back to a local write.
#[derive(Debug)]
pub enum SetupError {
    Unavailable,
    Failed(String),
}

/// The wizard seed snapshot, from the server's resolved view; `provider`
/// names the provider the failed session used (the runtime's own
/// `_named_provider` resolution), if any.
pub async fn status(client: &Client, provider: Option<&str>) -> Result<SetupStatus, SetupError> {
    let value = call(
        client,
        method::SETUP_STATUS,
        json!(StatusParams { provider }),
    )
    .await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

/// Store the API key server-side: the server derives the env var from its
/// own resolved config and owns the keyring/`.env` writes.
pub async fn store_credential(
    client: &Client,
    provider: &str,
    api_key: &str,
    custom_domain: bool,
    cwd: Option<&str>,
) -> Result<StoreOutcome, SetupError> {
    let params = serde_json::to_value(StoreCredential {
        provider,
        api_key,
        custom_domain,
        cwd,
    })
    .map_err(|error| SetupError::Failed(error.to_string()))?;
    let value = call(client, method::SETUP_STORE_CREDENTIAL, params).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

/// Land the wizard's choices; absent fields mean "keep the config".
pub async fn submit_choices(
    client: &Client,
    choices: &SubmitChoices,
) -> Result<SubmitOutcome, SetupError> {
    let params =
        serde_json::to_value(choices).map_err(|error| SetupError::Failed(error.to_string()))?;
    let value = call(client, method::SETUP_SUBMIT_CHOICES, params).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

/// One request with the old-server skew classified.
pub(super) async fn call(
    client: &Client,
    method_name: &str,
    params: serde_json::Value,
) -> Result<serde_json::Value, SetupError> {
    client
        .request_err(method_name, params)
        .await
        .map_err(into_setup_error)
}

pub(super) fn into_setup_error(error: RpcError) -> SetupError {
    if is_method_not_found(&error) {
        SetupError::Unavailable
    } else {
        SetupError::Failed(format!("[{}] {}", error.code(), error.message))
    }
}

/// Whether `error` is an `invalid_params` / `-32602` rejection naming `field`
/// in `data.issues` (app-server's wire format) or directly in `error.message`.
pub(super) fn is_unknown_param(error: &RpcError, field: &str) -> bool {
    let invalid_params =
        error.code.as_str() == Some("invalid_params") || error.code.as_i64() == Some(-32602);
    if !invalid_params {
        return false;
    }
    if error.message.contains(field) || error.message.contains("Extra inputs are not permitted") {
        return true;
    }
    error
        .data
        .as_ref()
        .and_then(|d| d.get("issues"))
        .and_then(|v| v.as_array())
        .is_some_and(|issues| {
            issues.iter().any(|issue| {
                let path_hit = issue
                    .get("path")
                    .and_then(|p| p.as_array())
                    .is_some_and(|path| path.iter().any(|seg| seg.as_str() == Some(field)));
                let msg_hit = issue
                    .get("message")
                    .and_then(|m| m.as_str())
                    .is_some_and(|m| m.contains(field));
                path_hit || msg_hit
            })
        })
}

fn is_false(value: &bool) -> bool {
    !*value
}

/// `method_not_found` (app-server `ProtocolErrorCode`) or JSON-RPC `-32601`.
fn is_method_not_found(error: &RpcError) -> bool {
    error.code.as_str() == Some("method_not_found") || error.code.as_i64() == Some(-32601)
}
