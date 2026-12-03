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

/// Legacy rollout-flag fallback, used only before `initialize` (pre-spawn
/// probe) or when talking to an older app-server that omits `cliAuthMechanism`.
pub fn env_flag_enabled() -> bool {
    std::env::var("VIBE_CLI_OIDC_ENABLED")
        .is_ok_and(|value| matches!(value.to_lowercase().as_str(), "1" | "true"))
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
