//! Local and RPC-backed slash commands (`/help`, `/status`, `/log`, `/whoami`, ...).

use std::sync::Arc;

use crate::server::method;
use crate::server::Client;
use serde_json::Value;

use super::event::{dispatch, reload_result, CommandEvent};
use super::provider_auth::{self, literal};
use super::submission::{new_message_id, NOTICE_TIMEOUT_SECS};
use crate::app::{App, Severity};
use crate::post_ready::{self, AccountReads};
use crate::transcript::local;
use crate::ui;
use crate::utils::text::format_count_markdown;

pub(super) const DATA_RETENTION_MESSAGE: &str = "## Your Data Helps Improve Mistral AI\n\nAt Mistral AI, we're committed to delivering the best possible experience. When you use Mistral models on our API, your interactions may be collected to improve our models, ensuring they stay cutting-edge, accurate, and helpful.\n\nManage your data settings [here](https://chat.mistral.ai/work?profile_dialog=privacy)";

pub fn help_text(app: &App) -> String {
    let mut lines = vec![
        "## Help".to_owned(),
        String::new(),
        "### Keyboard Shortcuts".to_owned(),
        String::new(),
        "- `Enter` Submit message".to_owned(),
        "- `Ctrl+J` / `Shift+Enter` Insert newline".to_owned(),
        "- `Escape` Interrupt agent or close dialogs".to_owned(),
        "- `Ctrl+C` Quit (or clear input if text present)".to_owned(),
        "- `Ctrl+G` Edit input in external editor".to_owned(),
        "- `Ctrl+O` Toggle tool output view".to_owned(),
        "- `Ctrl+R` Search prompt history".to_owned(),
        "- `Ctrl+S` Stash the input (restored after the next submit)".to_owned(),
        "- `Ctrl+T` Start or stop voice recording (voice mode)".to_owned(),
        "- `Shift+Tab` Cycle through approval policies (ask, accept-edits, ...)".to_owned(),
        "- `Esc Esc` Rewind to a previous message (when input is empty)".to_owned(),
        String::new(),
        "### Special Features".to_owned(),
        String::new(),
        "- `!<command>` Execute bash command directly".to_owned(),
        "- `@path/to/file/` Autocompletes file paths".to_owned(),
        String::new(),
        "### Commands".to_owned(),
        String::new(),
    ];
    let mut commands = super::builtin(|feature| feature.is_on(app));
    commands.sort_by(|a, b| a.0.cmp(&b.0));
    for (aliases, description) in commands {
        lines.push(format!("- {aliases}: {description}"));
    }
    lines.join("\n")
}

pub(crate) fn add_text(app: &mut App, text: &str) {
    local::add_command_result(&mut app.view.transcript, &new_message_id(), text);
}

pub(super) fn copy_last_agent_message(app: &mut App) {
    let Some(text) = app.view.transcript.last_assistant_message() else {
        ui::notice::show(
            app,
            Severity::Information,
            "No agent message available to copy",
            NOTICE_TIMEOUT_SECS,
        );
        return;
    };
    crate::clipboard::copy_to_clipboard(&text);
    crate::telemetry::user_copied_text(app, &text, None);
    ui::notice::show(
        app,
        Severity::Information,
        "Last agent message copied to clipboard",
        NOTICE_TIMEOUT_SECS,
    );
}

pub(super) fn status_text(app: &App) -> String {
    let stats = &app.session.stats;
    let session_cached = if stats.session_cached_tokens > 0 {
        format!(
            ", including {} cached",
            format_count_markdown(stats.session_cached_tokens)
        )
    } else {
        String::new()
    };
    let last_turn_cached = if stats.last_turn_cached_tokens > 0 {
        format!(
            ", including {} cached",
            format_count_markdown(stats.last_turn_cached_tokens)
        )
    } else {
        String::new()
    };
    format!(
        "## Agent Statistics\n\n- **Steps**: {}\n- **Session Prompt Tokens**: {}{session_cached}\n- **Session Completion Tokens**: {}\n- **Session Total LLM Tokens**: {}\n- **Last Turn Tokens**: {}{last_turn_cached}\n- **Cost**: ${:.4}",
        format_count_markdown(stats.steps),
        format_count_markdown(stats.session_prompt_tokens),
        format_count_markdown(stats.session_completion_tokens),
        format_count_markdown(stats.total_tokens()),
        format_count_markdown(stats.last_turn_prompt_tokens + stats.last_turn_completion_tokens),
        stats.cost(),
    )
}

pub(super) fn read_log(app: &mut App, client: &Arc<Client>) {
    let Some((session_id, tx)) = dispatch(app) else {
        return;
    };
    let client = client.clone();
    crate::work::spawn(async move {
        let result = client
            .request(
                method::SESSION_LOG_READ,
                serde_json::json!({"sessionId": session_id}),
            )
            .await;
        let result = match result {
            Ok(value) if value.pointer("/log/enabled") == Some(&serde_json::Value::Bool(false)) => {
                CommandEvent::Error("Session logging is disabled in configuration.".to_owned())
            }
            Ok(value) if value.pointer("/log/persisted") != Some(&serde_json::Value::Bool(true)) => {
                CommandEvent::Error("The current session has not been persisted yet.".to_owned())
            }
            Ok(value) => match value.pointer("/log/path").and_then(serde_json::Value::as_str) {
                Some(path) => CommandEvent::Result(format!("## Current Log Directory\n\n`{path}`\n\nYou can send this directory to share your interaction.")),
                None => CommandEvent::Error("The current session has not been persisted yet.".to_owned()),
            },
            Err(error) => CommandEvent::Error(format!("Failed to read session log: {error}")),
        };
        let _ = tx.try_send(result);
    });
}

pub(super) fn rename_session(app: &mut App, client: &Arc<Client>, value: &str) {
    let title = value
        .split_once(char::is_whitespace)
        .map(|(_, value)| value.trim())
        .unwrap_or("");
    if title.is_empty() {
        if let Some(tx) = app.command_tx.clone() {
            let _ = tx.try_send(CommandEvent::Error("Usage: /rename <title>".to_owned()));
        }
        return;
    }
    let title = title.to_owned();
    let Some((session_id, tx)) = dispatch(app) else {
        return;
    };
    let client = client.clone();
    crate::work::spawn(async move {
        let result = client
            .request(
                method::SESSION_RENAME,
                serde_json::json!({"sessionId": session_id, "title": title}),
            )
            .await;
        let event = match result {
            Ok(value) => value
                .get("title")
                .and_then(serde_json::Value::as_str)
                .map(|title| CommandEvent::Renamed(title.to_owned()))
                .unwrap_or_else(|| {
                    CommandEvent::Error("Failed to rename session: invalid response".to_owned())
                }),
            Err(error) => CommandEvent::Error(format!(
                "Failed to rename session: {}",
                crate::server::request_error::describe(&error)
            )),
        };
        let _ = tx.try_send(event);
    });
}

pub(super) fn reload_config(app: &mut App, client: &Arc<Client>) {
    let Some((session_id, tx)) = dispatch(app) else {
        return;
    };
    app.begin_command_loading(crate::ui::loading::RELOADING_STATUS);
    let client = client.clone();
    crate::work::spawn(async move {
        let result = client
            .request(
                method::CONFIG_RELOAD,
                serde_json::json!({"sessionId": session_id, "reloadRuntime": true}),
            )
            .await;
        let event = match result {
            Ok(value) => reload_result(value),
            // The server's reason; the context alone would only say the request failed.
            Err(error) => CommandEvent::Error(format!(
                "Failed to reload config: {}",
                crate::server::request_error::describe(&error)
            )),
        };
        crate::input::deliver(Some(tx), event).await;
    });
}

pub(super) fn whoami(app: &mut App, client: &Arc<Client>) {
    // The post-ready fetch already read identity and account, so only a model
    // switch (a different credential) re-reads them; the credential source is
    // always read fresh, like `/status`.
    let model = crate::usage_gauge::account_model(app).to_owned();
    let cached = app.whoami.hit(&model).cloned();
    let Some((session_id, tx)) = dispatch(app) else {
        if let Some(reads) = &cached {
            add_text(app, &whoami_text(reads, None));
        }
        return;
    };
    if cached.is_none() {
        app.begin_command_loading(crate::ui::loading::COMMAND_LOADING_STATUS);
        app.whoami.ask(model.clone());
    }
    let client = client.clone();
    crate::work::spawn(async move {
        let auth = provider_auth::read(&client, &session_id);
        let (reads, auth) = match cached {
            Some(reads) => (Some(reads), auth.await),
            None => tokio::join!(
                post_ready::read_identity_account(&client, &session_id),
                auth
            ),
        };
        let _ = tx.try_send(CommandEvent::Whoami { model, reads, auth });
    });
}

/// Display name: full name, else first name, else the email. The wire carries
/// `firstName`/`lastName` only: the server's `IdentityView.name` is not serialized.
fn identity_name(identity: &Value, email: Option<&str>) -> Option<String> {
    let part = |key: &str| {
        identity
            .get(key)
            .and_then(serde_json::Value::as_str)
            .filter(|value| !value.is_empty())
    };
    match (part("firstName"), part("lastName")) {
        (Some(first), Some(last)) => Some(format!("{first} {last}")),
        (Some(first), None) => Some(first.to_owned()),
        _ => email.map(str::to_owned),
    }
}

/// The `/whoami` body, or a fallback without an identity, then the credential source and the switch offer.
pub fn whoami_text(reads: &AccountReads, auth: Option<&Value>) -> String {
    let mut lines = vec!["## Who am I".to_owned(), String::new()];
    let auth = auth.or(reads.auth.as_ref());
    let source = auth.and_then(provider_auth::active_source_line);
    let offer = crate::startup::banners::plan_offer(&reads.account, auth)
        .and_then(|o| o.switch_key.then_some(o.text));
    if reads.identity.is_null() {
        lines.push("No Mistral account information is available.".to_owned());
        if let Some(source) = source {
            lines.extend([String::new(), source]);
        }
        lines.extend(offer.into_iter().flat_map(|text| [String::new(), text]));
        return lines.join("\n");
    }
    let identity = &reads.identity;
    let email = identity
        .get("email")
        .and_then(Value::as_str)
        .filter(|email| !email.is_empty());
    let name = identity_name(identity, email);
    if let Some(name) = name.filter(|name| Some(name.as_str()) != email) {
        lines.push(format!("- **Name**: {name}"));
    }
    if let Some(email) = email {
        lines.push(format!("- **Email**: {email}"));
    }
    for (label, key) in [("Workspace", "workspace"), ("Organization", "organization")] {
        if let Some(name) = identity
            .pointer(&format!("/{key}/name"))
            .and_then(Value::as_str)
        {
            lines.push(format!("- **{label}**: {name}"));
        }
    }
    if let Some(plan) = post_ready::plan_title(&reads.account) {
        lines.push(format!("- **Plan**: {plan}"));
    }
    for (label, key) in [
        ("API key", "preview"),
        ("Key scope", "scope"),
        ("Access scope", "accessScope"),
    ] {
        if let Some(value) = reads
            .account
            .pointer(&format!("/apiKey/{key}"))
            .and_then(Value::as_str)
        {
            lines.push(format!("- **{label}**: {}", literal(value)));
        }
    }
    lines.extend(source);
    lines.extend(offer.into_iter().flat_map(|text| [String::new(), text]));
    lines.join("\n")
}
