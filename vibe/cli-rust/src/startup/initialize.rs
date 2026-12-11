//! The connection's `initialize` and `initialized`, with the shared server's environment.

use anyhow::{Context, Result};
use serde_json::{json, Value};

use super::{entrypoint, CLIENT_NAME};
use crate::server::{
    method, Client, ClientCapabilities, ClientInfo, InitializeParams, CALLBACK_KINDS,
};

/// Initialize the connection and return the server's version. Shared by the
/// handshake and the setup round, which runs it before its `setup/*` calls
/// (those are valid on an initialized connection, before any session).
pub async fn initialize_connection(client: &Client) -> Result<String> {
    initialize_connection_with(client, None).await
}

/// [`initialize_connection`], sending the connection's environment: the shared server's sessions run with it.
pub async fn initialize_connection_with(
    client: &Client,
    environment: Option<&crate::shared_server::ConnectionEnvironment>,
) -> Result<String> {
    let init = InitializeParams {
        client_info: ClientInfo {
            name: CLIENT_NAME.into(),
            entrypoint: Some(entrypoint().into()),
            version: env!("CARGO_PKG_VERSION").into(),
            title: Some("Vibe Rust".into()),
            terminal_emulator: crate::terminal_detect::detect().into(),
        },
        capabilities: ClientCapabilities {
            callback_kinds: CALLBACK_KINDS.iter().map(|k| (*k).into()).collect(),
            child_session_events: true,
            ..Default::default()
        },
    };
    let mut value = serde_json::to_value(&init)?;
    if let Some(environment) = environment {
        value["environment"] = serde_json::to_value(environment)?;
    }
    let initialized = client
        .request(method::INITIALIZE, value)
        .await
        .context("initialize")?;
    client
        .notify(method::INITIALIZED, json!({}))
        .await
        .context("initialized")?;
    // The server names its own pid so the client can tell its leases from
    // another process's; absent on an older server, and then nothing exempts.
    if let Some(pid) = initialized
        .pointer("/processId")
        .and_then(Value::as_u64)
        .and_then(|pid| u32::try_from(pid).ok())
    {
        client.set_server_pid(pid);
    }
    if let Some(mechanism) = initialized
        .pointer("/cliAuthMechanism")
        .and_then(Value::as_str)
        .and_then(crate::server::CliAuthMechanism::from_wire)
    {
        client.set_cli_auth_mechanism(mechanism);
    }
    if let Some(syntax) = initialized
        .pointer("/shellCommandSyntax")
        .and_then(Value::as_str)
        .and_then(crate::shell_syntax::ShellSyntax::from_wire)
    {
        client.set_shell_syntax(syntax);
    }
    Ok(initialized
        .pointer("/serverInfo/version")
        .and_then(Value::as_str)
        .unwrap_or(env!("CARGO_PKG_VERSION"))
        .to_owned())
}
