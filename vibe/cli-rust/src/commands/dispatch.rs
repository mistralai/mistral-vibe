//! Built-in slash-command dispatch.

use std::sync::Arc;

use tokio::sync::mpsc;

use super::clear::clear_history;
use super::simple::{
    add_text, copy_last_agent_message, help_text, read_log, reload_config, rename_session,
    DATA_RETENTION_MESSAGE,
};
use super::stress;
use super::submission::clear_and_remember;
use crate::app::{App, Severity};
use crate::server::Client;
use crate::{config, log_level_picker, mcp, model_picker, paste_image, rewind, theme_picker, ui};

pub(super) fn run_command(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    command: &str,
    value: &str,
) -> bool {
    clear_and_remember(app, value);
    crate::telemetry::slash_command_used(app, command, "builtin");
    match command {
        "/exit" => return true,
        "/login" => super::login::run(app, client),
        "/logout" => super::logout::run(app, client),
        "/config" => config::open(app, client, config_tx, None),
        "/sandbox" if app.config_screen.sandbox_available => {
            config::open(app, client, config_tx, Some("/sandbox"));
        }
        "/sandbox" => ui::notice::show_sticky(
            app,
            Severity::Warning,
            "The /sandbox shortcut is disabled for this session.",
        ),
        "/release-notes" | "/whatsnew" => crate::release_notes::open(app),
        "/voice" => crate::voice_app::open(app),
        "/proxy-setup" => crate::proxy_setup::open(app, client),
        "/theme" => {
            crate::terminal_events::refresh_palette();
            theme_picker::open(app);
        }
        "/model" => model_picker::open(app, client),
        "/thinking" => super::thinking::command(app, client, command_args(value)),
        "/log-level" => log_level_picker::open(app),
        "/debug" => crate::debug_console::toggle(app, client),
        "/resume" | "/continue" => {
            crate::sessions_page::open(app, client, crate::sessions_page::Trigger::ResumeCommand)
        }
        "/sessions" => {
            crate::sessions_page::open(app, client, crate::sessions_page::Trigger::SessionsCommand)
        }
        "/storage" => crate::storage_panel::open(app, client),
        "/rewind" => rewind::command(app, client),
        "/cd" => super::cd::run(app, client, command_args(value)),
        "/branch" | "/fork" => super::branch::branch_session(app, client),
        "/mcp" | "/connectors" => mcp::show(app, client, value),
        "/plugins" => crate::plugins::show(app, client),
        "/trusted-folders" => crate::trusted_folders::show(app, client),
        "/hooks" => crate::hooks::show(app, client),
        "/context" => crate::context_app::open(app, client),
        "/scratchpad" => crate::scratchpad::open(app, client),
        "/btw" => crate::side_question::command(app, client, command_args(value)),
        "/reload-plugins" => crate::plugins::reload(app, client),
        "/skills" => crate::skills_browser::show(app, client),
        "/agent" => super::agent::command(app, client, command_args(value)),
        "/help" => add_text(app, &help_text(app)),
        "/clear" | "/new" | "/clean" => clear_history(app, client, value),
        "/compact" => super::compact::start_compact(app, client, value, false),
        "/copy" => copy_last_agent_message(app),
        "/export" => super::export::command(app, client, command_args(value)),
        "/find" => crate::transcript_search::command(app, command_args(value)),
        "/raw" => super::raw::command(app, command_args(value)),
        "/paste-image" => paste_image::request(app, true, false),
        "/status" => super::provider_auth::status(app, client),
        "/log" => read_log(app, client),
        "/rename" => rename_session(app, client, value),
        "/loop" => crate::loops::open(app),
        "/goal" => crate::goal::command(app, client, command_args(value)),
        "/pr" if app.artifacts_modal.enabled => crate::artifacts_modal::show(app, client),
        "/pr" => ui::notice::show_sticky(
            app,
            Severity::Warning,
            "Turn on enable_pr_monitoring to use /pr",
        ),
        "/reload" => reload_config(app, client),
        "/retry" => {
            let args = command_args(value);
            super::retry::start_retry(app, client, args);
        }
        "/whoami" => super::whoami::run(app, client),
        "/org" | "/workspace" => crate::org_picker::open(app, client),
        "/usage" => crate::usage_app::open(app, client),
        "/data-retention" => add_text(app, DATA_RETENTION_MESSAGE),
        "/stress" => {
            let args = command_args(value);
            stress::toggle(app, client, args);
        }
        _ => ui::notice::show_sticky(
            app,
            Severity::Warning,
            &format!("Command {command} is not implemented"),
        ),
    }
    false
}

/// The command's arguments: input after the command word.
fn command_args(value: &str) -> &str {
    value
        .split_once(char::is_whitespace)
        .map(|(_, rest)| rest)
        .unwrap_or_default()
        .trim()
}
