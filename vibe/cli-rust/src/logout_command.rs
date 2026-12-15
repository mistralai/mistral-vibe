//! Sessionless `vibe logout` command and shared sign-out message formatting.

use std::process::ExitCode;
use std::time::Duration;

use anyhow::{Context, Result};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::server::deadline::{within, REQUEST_TIMEOUT};
use crate::server::{
    method, signal, Client, ClientCapabilities, ClientInfo, InitializeParams, Launch, RpcError,
};

/// Bounded wait for `setup/logout`: exceeds macOS Keychain's 60s unlock timeout plus OIDC revocation.
pub const LOGOUT_TIMEOUT: Duration = Duration::from_secs(90);

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LogoutResponse {
    pub signed_out: bool,
    #[serde(default)]
    pub cleared_oidc: bool,
    #[serde(default)]
    pub cleared_api_key: bool,
    #[serde(default)]
    pub env_var_still_set: Option<String>,
}

/// Terminal confirmation message printed after signing out (`vibe logout` and post-TUI exit).
pub fn cli_message(response: &LogoutResponse) -> String {
    match (response.signed_out, response.env_var_still_set.as_deref()) {
        (true, None) => {
            "Signed out of Mistral Vibe. Run \"vibe\" or \"vibe --setup\" to sign in again."
                .to_owned()
        }
        (true, Some(env_var)) => format!(
            "Cleared stored Mistral Vibe credentials, but {env_var} is still set in your shell environment. Run \"unset {env_var}\" to finish signing out."
        ),
        (false, Some(env_var)) => format!(
            "No stored credentials to clear, but {env_var} is set in your shell environment. Run \"unset {env_var}\" to sign out."
        ),
        (false, None) => "You are already signed out.".to_owned(),
    }
}

/// In-TUI transcript message when `/logout` did not clear any persisted credentials.
pub fn tui_message(response: &LogoutResponse) -> String {
    match response.env_var_still_set.as_deref() {
        Some(env_var) => format!(
            "No stored credentials to clear. `{env_var}` is set in your shell environment.\n\nExit Vibe and run `unset {env_var}` to sign out."
        ),
        None => "You are already signed out.".to_owned(),
    }
}

/// Format an RPC error from `setup/logout`, handling old-server skew cleanly.
pub fn error_message(error: &RpcError) -> String {
    if is_method_not_found(error) {
        return "Sign-out is unavailable: update the Mistral Vibe CLI and app-server.".to_owned();
    }
    format!("Failed to sign out: {}", error.message)
}

fn is_method_not_found(error: &RpcError) -> bool {
    error.code.as_str() == Some("method_not_found") || error.code.as_i64() == Some(-32601)
}

pub async fn run(launch: Launch) -> ExitCode {
    match run_command(launch).await {
        Ok(response) => {
            println!("{}", cli_message(&response));
            ExitCode::SUCCESS
        }
        Err(error) => {
            eprintln!("vibe logout: {error:#}");
            ExitCode::from(1)
        }
    }
}

async fn run_command(launch: Launch) -> Result<LogoutResponse> {
    let mut shutdown = signal::install()?;
    let (client, child, _notifications, _crash) =
        Client::spawn(launch.without_target_preload()).await?;
    client.set_deny_callbacks(true);
    let result = tokio::select! {
        biased;
        _ = shutdown.wait() => Err(anyhow::anyhow!("interrupted")),
        result = execute(&client) => result,
    };
    client.close_stdin().await;
    child.wait_with_grace().await;
    result
}

async fn execute(client: &Client) -> Result<LogoutResponse> {
    let init = InitializeParams {
        client_info: ClientInfo {
            name: "vibe_logout".into(),
            entrypoint: Some("cli".into()),
            version: env!("CARGO_PKG_VERSION").into(),
            title: None,
            terminal_emulator: crate::terminal_detect::detect().into(),
        },
        capabilities: ClientCapabilities::default(),
    };
    request(client, method::INITIALIZE, serde_json::to_value(init)?).await?;
    client.notify(method::INITIALIZED, json!({})).await?;
    let value = within(
        method::SETUP_LOGOUT,
        LOGOUT_TIMEOUT,
        client.request_err(method::SETUP_LOGOUT, json!({})),
    )
    .await?
    .map_err(|error| anyhow::anyhow!("{}", error_message(&error)))?;
    serde_json::from_value(value).context("setup/logout returned an invalid response")
}

async fn request(client: &Client, method: &str, params: Value) -> Result<Value> {
    within(method, REQUEST_TIMEOUT, client.request(method, params))
        .await?
        .with_context(|| format!("{method} failed"))
}
