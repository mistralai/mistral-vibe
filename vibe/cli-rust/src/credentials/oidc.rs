//! The connection's first-party credential headers, for client-owned requests.

use std::collections::BTreeMap;
use std::ffi::OsStr;
use std::path::{Path, PathBuf};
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
    env_flag_enabled_from(std::env::var("VIBE_CLI_OIDC_ENABLED").ok().as_deref())
}

/// Cross-platform opt-out rule for `VIBE_CLI_OIDC_ENABLED`: enabled unless
/// explicitly set to `0`, `false`, `no`, or `off` (case-insensitive).
pub fn env_flag_enabled_from(raw: Option<&str>) -> bool {
    raw.is_none_or(|value| {
        !matches!(
            value.trim().to_ascii_lowercase().as_str(),
            "0" | "false" | "no" | "off"
        )
    })
}

// Present on Windows while a legacy Credential Manager or 3.2.3 overflow
// bundle may remain after sign-out started; blocks migration.
const SIGN_OUT_PENDING_FILE_NAME: &str = "oidc_tokens.sign_out_pending";
const WINDOWS_USER_DIR_NAME: &str = "MistralVibe";

/// Cheap pre-spawn check for whether a local CLI OIDC session may exist.
pub fn has_stored_oidc_session() -> bool {
    let mechanism = persisted_auth_mechanism();
    if mechanism.as_deref() == Some("api_key") {
        return false;
    }
    let home = crate::utils::paths::vibe_home();
    let plain = || home.as_deref().is_some_and(has_oidc_tokens_file);
    let fallback = || {
        allows_auto_fallback(
            cfg!(target_os = "linux"),
            cfg!(target_os = "macos"),
            is_ssh_session(),
        ) && home.as_deref().is_some_and(has_fallback_oidc_tokens_file)
    };
    let sign_out_pending = || has_sign_out_pending_marker(home.as_deref());
    let sealed = || {
        home.as_deref()
            .is_some_and(has_sealed_or_migratable_oidc_tokens)
    };
    let keyring = || !sign_out_pending() && super::keyring::has_oidc_tokens_in_keyring();
    let store = std::env::var("VIBE_TOKEN_STORE")
        .ok()
        .map(|value| value.trim().to_ascii_lowercase());
    match store.as_deref() {
        Some("memory") => false,
        Some("file") => plain(),
        Some("keyring") => sealed() || keyring(),
        None | Some("") => {
            // Optimistic overlap hint; session/start enforces the authoritative token store.
            if plain() || fallback() || sealed() || mechanism.as_deref() == Some("oidc") {
                return true;
            }
            keyring()
        }
        _ => false,
    }
}

fn has_sealed_or_migratable_oidc_tokens(home: &Path) -> bool {
    let local_app_data = std::env::var_os("LOCALAPPDATA");
    has_sealed_or_migratable_oidc_tokens_on(home, local_app_data.as_deref(), cfg!(windows))
}

fn has_sealed_or_migratable_oidc_tokens_on(
    home: &Path,
    local_app_data: Option<&OsStr>,
    is_windows: bool,
) -> bool {
    has_sealed_oidc_tokens_file(home)
        || (!has_sign_out_pending_marker_on(Some(home), local_app_data, is_windows)
            && has_overflow_oidc_tokens_file(home))
}

fn sign_out_pending_path_from(
    home: Option<&Path>,
    local_app_data: Option<&OsStr>,
) -> Option<PathBuf> {
    if let Some(dir) = local_app_data.and_then(|value| match value.to_str() {
        Some(text) => {
            let trimmed = text.trim();
            (!trimmed.is_empty()).then(|| PathBuf::from(trimmed))
        }
        None => (!value.is_empty()).then(|| PathBuf::from(value)),
    }) {
        return Some(
            dir.join(WINDOWS_USER_DIR_NAME)
                .join(SIGN_OUT_PENDING_FILE_NAME),
        );
    }
    home.map(|dir| dir.join(SIGN_OUT_PENDING_FILE_NAME))
}

fn has_sign_out_pending_marker_on(
    home: Option<&Path>,
    local_app_data: Option<&OsStr>,
    is_windows: bool,
) -> bool {
    if !is_windows {
        return false;
    }
    let Some(path) = sign_out_pending_path_from(home, local_app_data) else {
        return false;
    };
    !matches!(
        path.symlink_metadata(),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound
    )
}

fn has_sign_out_pending_marker(home: Option<&Path>) -> bool {
    let local_app_data = std::env::var_os("LOCALAPPDATA");
    has_sign_out_pending_marker_on(home, local_app_data.as_deref(), cfg!(windows))
}

fn has_oidc_tokens_file(home: &Path) -> bool {
    has_plain_bundle(home, "cli-oidc:v1:tokens")
}

/// Mirrors Python's `is_ssh_session()` for macOS SSH fallback detection.
fn is_ssh_session() -> bool {
    ["SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"]
        .iter()
        .any(|var| {
            std::env::var(var)
                .ok()
                .is_some_and(|value| !value.trim().is_empty())
        })
}

/// Only macOS SSH auto-mode sessions use the dedicated fallback entry on macOS.
fn allows_macos_ssh_fallback(is_macos: bool, over_ssh: bool) -> bool {
    is_macos && over_ssh
}

/// Linux auto mode (always) and macOS SSH auto mode use the fallback entry.
fn allows_auto_fallback(is_linux: bool, is_macos: bool, over_ssh: bool) -> bool {
    is_linux || allows_macos_ssh_fallback(is_macos, over_ssh)
}

/// Auto mode falls back here when the OS keyring fails at runtime.
fn has_fallback_oidc_tokens_file(home: &Path) -> bool {
    has_plain_bundle(home, "cli-oidc:v1:tokens:fallback")
}

/// Vibe 3.2.3 kept a bundle too large for Credential Manager here, moved into
/// the encrypted file on first use.
fn has_overflow_oidc_tokens_file(home: &Path) -> bool {
    has_plain_bundle(home, "cli-oidc:v1:tokens:overflow")
}

fn has_plain_bundle(home: &Path, entry: &str) -> bool {
    stored_oidc_entry(home, "oidc_tokens.json", entry).is_some_and(|token| {
        serde_json::from_str::<serde_json::Value>(&token).is_ok_and(|parsed| parsed.is_object())
    })
}

/// Windows keeps the bundle encrypted in a file, with only its key in the keyring.
fn has_sealed_oidc_tokens_file(home: &Path) -> bool {
    stored_oidc_entry(home, "oidc_tokens.sealed.json", "cli-oidc:v1:sealed-tokens")
        .is_some_and(|sealed| !sealed.is_empty())
}

fn stored_oidc_entry(home: &Path, file_name: &str, name: &str) -> Option<String> {
    let raw = std::fs::read_to_string(home.join(file_name)).ok()?;
    let value: serde_json::Value = serde_json::from_str(&raw).ok()?;
    if value.get("version").and_then(serde_json::Value::as_u64) != Some(1) {
        return None;
    }
    value.get("entries")?.get(name)?.as_str().map(str::to_owned)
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

#[cfg(test)]
mod tests;
