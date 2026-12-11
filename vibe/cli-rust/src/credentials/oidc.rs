//! The connection's first-party credential headers, for client-owned requests.

use std::collections::BTreeMap;
use std::time::Duration;

use serde::Deserialize;
use serde_json::json;

use crate::credentials::RequestCredential;
use crate::server::{CliAuthMechanism, Client};

/// Whether the connection uses CLI OIDC for first-party Mistral requests.
/// Prefers the server-bound mechanism from `initialize` / setup rebinds;
/// falls back to the rollout flag only for the pre-initialize window or older
/// servers that omit `cliAuthMechanism` (counterpart to
/// `setup::wizard::context::OnboardingContext::from_status`).
pub fn uses_oidc_for_client(client: Option<&Client>) -> bool {
    match client.and_then(Client::cli_auth_mechanism) {
        Some(CliAuthMechanism::Oidc) => true,
        Some(CliAuthMechanism::ApiKey) => false,
        None => env_flag_enabled(),
    }
}

/// Legacy rollout-flag fallback, used only when talking to an older app-server
/// that omits `cliAuthMechanism`.
pub fn env_flag_enabled() -> bool {
    let raw = std::env::var("VIBE_CLI_OIDC_ENABLED").ok();
    env_flag_enabled_or(raw.as_deref(), !cfg!(windows))
}

/// Opt-out everywhere; `default` applies when the flag is unset or blank
/// (off on Windows until encrypted Windows OIDC token storage ships).
pub fn env_flag_enabled_or(raw: Option<&str>, default: bool) -> bool {
    match raw.map(str::trim).filter(|value| !value.is_empty()) {
        None => default,
        Some(value) => !matches!(
            value.to_ascii_lowercase().as_str(),
            "0" | "false" | "no" | "off"
        ),
    }
}

/// Cheap pre-spawn check for whether a local CLI OIDC session may exist.
pub fn has_stored_oidc_session() -> bool {
    let mechanism = persisted_auth_mechanism();
    if mechanism.as_deref() == Some("api_key") {
        return false;
    }
    let store = std::env::var("VIBE_TOKEN_STORE")
        .ok()
        .map(|value| value.trim().to_ascii_lowercase());
    match store.as_deref() {
        Some("memory") => false,
        Some("file") => has_oidc_tokens_file(),
        Some("keyring") => super::keyring::has_oidc_tokens_in_keyring(),
        None | Some("") => {
            // Optimistic overlap hint; session/start enforces the authoritative token store.
            if has_oidc_tokens_file() || mechanism.as_deref() == Some("oidc") {
                return true;
            }
            super::keyring::has_oidc_tokens_in_keyring()
        }
        _ => false,
    }
}

fn has_oidc_tokens_file() -> bool {
    let Some(path) = crate::utils::paths::vibe_home().map(|home| home.join("oidc_tokens.json"))
    else {
        return false;
    };
    let Ok(raw) = std::fs::read_to_string(path) else {
        return false;
    };
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return false;
    };
    if value.get("version").and_then(serde_json::Value::as_u64) != Some(1) {
        return false;
    }
    value
        .get("entries")
        .and_then(serde_json::Value::as_object)
        .is_some_and(|entries| {
            entries
                .get("cli-oidc:v1:tokens")
                .and_then(serde_json::Value::as_str)
                .is_some_and(|token| {
                    serde_json::from_str::<serde_json::Value>(token)
                        .is_ok_and(|parsed| parsed.is_object())
                })
        })
}

fn persisted_auth_mechanism() -> Option<String> {
    let path = crate::utils::paths::vibe_home()?.join("auth_mechanism.json");
    let raw = std::fs::read_to_string(path).ok()?;
    let value: serde_json::Value = serde_json::from_str(&raw).ok()?;
    value.get("mechanism")?.as_str().map(str::to_owned)
}

#[derive(Deserialize)]
struct HeadersResponse {
    headers: BTreeMap<String, String>,
}

pub async fn headers(
    client: Option<&Client>,
    url: &str,
    credential: &RequestCredential,
) -> Result<BTreeMap<String, String>, String> {
    if let RequestCredential::ApiKey(api_key) = credential {
        return Ok(BTreeMap::from([(
            "Authorization".into(),
            format!("Bearer {api_key}"),
        )]));
    }
    let client = client.ok_or("OIDC authentication needs the app server")?;
    let value = tokio::time::timeout(
        Duration::from_secs(60),
        client.request_err("platformCredentials/headers", json!({"url": url})),
    )
    .await
    .map_err(|_| "OIDC credential resolution timed out")?
    .map_err(failure_message)?;
    let response: HeadersResponse =
        serde_json::from_value(value).map_err(|_| "Invalid OIDC credential response")?;
    if !response.headers.contains_key("Authorization") {
        return Err("OIDC credential response has no authorization".into());
    }
    Ok(response.headers)
}

/// The server's own message when its credential was refused after a successful refresh.
fn failure_message(error: crate::server::RpcError) -> String {
    let reason = error.data.as_ref().and_then(|d| d.get("reason"));
    if reason.and_then(|r| r.as_str()) == Some("unauthorized_after_refresh") {
        return error.message;
    }
    "OIDC credential resolution failed; explicitly re-login".into()
}
