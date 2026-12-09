//! CLI `vibe logout` parsing, `/logout` slash command registration, and message formatting.

use clap::Parser;
use serde_json::json;

use vibe_rs::cli::{Cli, CliCommand};
use vibe_rs::commands::{drops_queue, is_side_channel, parse};
use vibe_rs::logout_command::{cli_message, error_message, tui_message, LogoutResponse};
use vibe_rs::server::RpcError;

#[test]
fn vibe_logout_parses_as_subcommand() {
    let cli = Cli::try_parse_from(["vibe", "logout"]).expect("parse vibe logout");
    assert!(matches!(cli.command, Some(CliCommand::Logout)));
    assert!(cli.initial_prompt.is_none());
}

#[test]
fn double_dash_logout_remains_initial_prompt() {
    let cli = Cli::try_parse_from(["vibe", "--", "logout"]).expect("parse vibe -- logout");
    assert!(cli.command.is_none());
    assert_eq!(cli.initial_prompt.as_deref(), Some("logout"));
}

#[test]
fn slash_logout_is_registered_non_side_channel_and_drops_queue() {
    assert_eq!(parse("/logout"), Some("/logout"));
    assert_eq!(parse("/LOGOUT"), Some("/logout"));
    assert!(!is_side_channel("/logout"));
    assert!(drops_queue("/logout"));
}

#[test]
fn logout_response_deserializes_wire_payload() {
    let signed_out: LogoutResponse = serde_json::from_value(json!({
        "signedOut": true,
        "clearedOidc": true,
        "clearedApiKey": false,
    }))
    .expect("deserialize signed-out response");
    assert!(signed_out.signed_out);
    assert!(signed_out.cleared_oidc);
    assert!(!signed_out.cleared_api_key);
    assert!(signed_out.env_var_still_set.is_none());

    let with_env: LogoutResponse = serde_json::from_value(json!({
        "signedOut": false,
        "clearedOidc": false,
        "clearedApiKey": false,
        "envVarStillSet": "MISTRAL_API_KEY",
    }))
    .expect("deserialize env-var response");
    assert!(!with_env.signed_out);
    assert_eq!(
        with_env.env_var_still_set.as_deref(),
        Some("MISTRAL_API_KEY")
    );
}

#[test]
fn logout_messages_cover_all_auth_states() {
    let signed_out = LogoutResponse {
        signed_out: true,
        cleared_oidc: true,
        cleared_api_key: false,
        env_var_still_set: None,
    };
    assert!(cli_message(&signed_out).contains("Signed out of Mistral Vibe"));

    let signed_out_with_env = LogoutResponse {
        signed_out: true,
        cleared_oidc: false,
        cleared_api_key: true,
        env_var_still_set: Some("MISTRAL_API_KEY".into()),
    };
    let msg = cli_message(&signed_out_with_env);
    assert!(msg.contains("Cleared stored Mistral Vibe credentials"));
    assert!(msg.contains("unset MISTRAL_API_KEY"));

    let env_only = LogoutResponse {
        signed_out: false,
        cleared_oidc: false,
        cleared_api_key: false,
        env_var_still_set: Some("MISTRAL_API_KEY".into()),
    };
    assert!(cli_message(&env_only).contains("unset MISTRAL_API_KEY"));
    assert!(tui_message(&env_only).contains("Exit Vibe and run `unset MISTRAL_API_KEY`"));

    let already_out = LogoutResponse {
        signed_out: false,
        cleared_oidc: false,
        cleared_api_key: false,
        env_var_still_set: None,
    };
    assert_eq!(cli_message(&already_out), "You are already signed out.");
    assert_eq!(tui_message(&already_out), "You are already signed out.");
}

#[test]
fn logout_error_message_classifies_method_not_found() {
    let old_server = RpcError {
        code: json!("method_not_found"),
        message: "Unknown method".into(),
        data: None,
    };
    assert!(error_message(&old_server).contains("Sign-out is unavailable"));

    let jsonrpc_not_found = RpcError {
        code: json!(-32601),
        message: "Method not found".into(),
        data: None,
    };
    assert!(error_message(&jsonrpc_not_found).contains("Sign-out is unavailable"));

    let failed = RpcError {
        code: json!("internal_error"),
        message: "Could not remove stored MISTRAL_API_KEY credentials".into(),
        data: None,
    };
    assert_eq!(
        error_message(&failed),
        "Failed to sign out: Could not remove stored MISTRAL_API_KEY credentials"
    );
}
