//! The prompt for a model's missing provider key, saved through `setup/store-credential`.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::app::App;
use crate::chat_input::Action;
use crate::config_write::Scope;
use crate::proxy_setup::Field;
use crate::server::{method, CliAuthMechanism, Client};
use crate::setup::auth::rpc::{self, SetupError, StoreOutcome};
use crate::telemetry::{self, event};
use crate::utils::text::first_line;

pub const PLACEHOLDER: &str = "Paste API key";
pub const HINT: &str = "Saved to your system keyring, or ~/.vibe/.env if there is none.";
pub const SAVING: &str = "Saving…";
/// After a failed turn: the turn is not resent for the user.
pub const SAVED_RESEND: &str = "Key saved. Send your message again.";

/// Where the prompt hands over once the key is saved.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub enum Then {
    /// Finish the `/model` pick the prompt interrupted, in the pick's scope,
    /// on the row picked: a config update may move the highlight meanwhile.
    Pick { scope: Scope, alias: String },
    /// Back to the chat after a failed turn; the user resends.
    #[default]
    Chat,
}

#[derive(Default)]
pub struct ProviderKeyApp {
    /// While set the prompt replaces the input box and owns every key.
    pub open: bool,
    /// `<model> requires <ENV>`.
    pub title: String,
    /// The provider `setup/store-credential` names.
    pub provider: String,
    /// The key being typed; drawn masked, never logged.
    pub field: Field,
    pub then: Then,
    /// Why the last save failed.
    pub error: Option<String>,
    /// A save is in flight, so Enter does not send a second one.
    pub saving: bool,
    /// This opening: joins its `vibe.api_key.*` events, and keeps an answer
    /// from settling a prompt opened after it.
    pub prompt_id: String,
    /// Saves that failed while this prompt was open.
    pub failed_saves: u32,
    /// `save_error` or `request_failed`, for the last failed save.
    pub error_type: Option<&'static str>,
}

/// A save's answer: the outcome and, once saved, the `config/read` that drops the marker.
pub struct Event {
    /// The prompt the save was sent from.
    pub prompt_id: String,
    pub outcome: Result<(), String>,
    /// `save_error` (the server did not complete it) or `request_failed`.
    pub error_type: Option<&'static str>,
    pub config: Option<Value>,
    pub cli_auth_mechanism: Option<CliAuthMechanism>,
}

/// Open the prompt when `alias` names a model whose provider key is missing; false otherwise.
pub fn ask(app: &mut App, alias: &str, then: Then) -> bool {
    let models = &app.model_picker.models;
    let Some(model) = models.iter().find(|m| m.alias == alias) else {
        return false;
    };
    let Some(missing) = &model.missing_api_key else {
        return false;
    };
    open_prompt(
        app,
        format!("{} requires {}", model.display_name, missing.env_var),
        missing.provider.clone(),
        then,
    )
}

/// Open the prompt for a named provider directly (e.g. Mistral 401 API-key replacement).
pub fn ask_for_mistral(app: &mut App) -> bool {
    open_prompt(
        app,
        "Mistral requires MISTRAL_API_KEY".to_owned(),
        "mistral".to_owned(),
        Then::Chat,
    )
}

fn open_prompt(app: &mut App, title: String, provider: String, then: Then) -> bool {
    if app.provider_key.open {
        return true;
    }
    app.provider_key = ProviderKeyApp {
        open: true,
        title,
        provider,
        then,
        prompt_id: Uuid::new_v4().to_string(),
        ..ProviderKeyApp::default()
    };
    record(app, event::API_KEY_OPENED, json!({}));
    true
}

/// A failed turn on the active model whose key is missing opens the prompt over the chat.
pub fn ask_for_active_model(app: &mut App) {
    let alias = app.model_picker.current_model.clone();
    ask(app, &alias, Then::Chat);
}

/// Esc: nothing is stored; the picker or the chat under the prompt is back.
pub fn close(app: &mut App) {
    finish(app, false);
}

/// Close the prompt, recording its one `done` event.
fn finish(app: &mut App, saved: bool) {
    let state = &app.provider_key;
    if state.open {
        let status = match (saved, state.failed_saves) {
            (true, _) => "success",
            (false, 0) => "cancelled",
            (false, _) => "error",
        };
        let mut properties = json!({"status": status, "failed_saves": state.failed_saves});
        if let Some(error_type) = state.error_type {
            properties["error_type"] = error_type.into();
        }
        record(app, event::API_KEY_DONE, properties);
    }
    app.provider_key = ProviderKeyApp::default();
}

pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => close(app),
        KeyCode::Enter if key.modifiers.is_empty() => submit(app, client),
        _ => {
            if let Some(action) = crate::keymap::action_for(&key) {
                app.provider_key.field.edit(action);
            }
        }
    }
}

/// A single-line input keeps only the first line of a paste.
pub fn paste(app: &mut App, text: &str) {
    for c in first_line(text).chars() {
        app.provider_key.field.edit(Action::Insert(c));
    }
}

/// Enter: send the typed key; an empty input or a save in flight does nothing.
fn submit(app: &mut App, client: &Arc<Client>) {
    let state = &mut app.provider_key;
    let api_key = state.field.text.trim().to_owned();
    if api_key.is_empty() || state.saving {
        return;
    }
    state.saving = true;
    state.error = None;
    let (prompt_id, provider) = (state.prompt_id.clone(), state.provider.clone());
    let cwd = app.session.cwd.clone();
    let session_id = app.session.session_id.clone();
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let stored = rpc::store_credential(&client, &provider, &api_key, false, cwd.as_deref());
        let (outcome, error_type, cli_auth_mechanism) = match stored.await {
            Ok(StoreOutcome::Completed {
                cli_auth_mechanism, ..
            }) => (
                Ok(()),
                None,
                cli_auth_mechanism
                    .as_deref()
                    .and_then(CliAuthMechanism::from_wire),
            ),
            Ok(StoreOutcome::EnvVarError { detail } | StoreOutcome::SaveError { detail }) => {
                (Err(detail), Some("save_error"), None)
            }
            Err(SetupError::Failed(error)) => (Err(error), Some("request_failed"), None),
            Err(SetupError::Unavailable) => (
                Err("the app server does not support it".to_owned()),
                Some("request_failed"),
                None,
            ),
        };
        let config = match (&outcome, session_id) {
            (Ok(()), Some(id)) => {
                let read = client.request(method::CONFIG_READ, json!({"sessionId": id}));
                read.await.ok().map(|response| response["config"].clone())
            }
            _ => None,
        };
        Event {
            prompt_id,
            outcome,
            error_type,
            config,
            cli_auth_mechanism,
        }
    });
}

/// Apply a save's answer: refresh the models, then finish the pick or show why it failed.
pub fn apply_event(app: &mut App, client: &Arc<Client>, event: Event) {
    if let Some(config) = event.config {
        crate::model_picker::apply_runtime(app, &json!({"runtime": {"config": config}}));
    }
    if !app.provider_key.open || event.prompt_id != app.provider_key.prompt_id {
        return;
    }
    if let Err(detail) = event.outcome {
        app.provider_key.saving = false;
        app.provider_key.error = Some(format!("Couldn't save the key: {detail}"));
        app.provider_key.failed_saves += 1;
        app.provider_key.error_type = event.error_type;
        return;
    }
    let then = app.provider_key.then.clone();
    finish(app, true);
    if let Some(mech) = event.cli_auth_mechanism {
        client.set_cli_auth_mechanism(mech);
        app.oidc_migration.pending_forced = false;
        app.whoami.clear();
        crate::post_ready::fetch(app, client);
    }
    match then {
        Then::Pick { scope, alias } if app.model_picker.open => {
            crate::model_picker::pick(app, client, scope, alias);
        }
        Then::Pick { .. } => {}
        Then::Chat => {
            let id = crate::commands::submission::new_message_id();
            crate::transcript::local::add_status(&mut app.view.transcript, &id, SAVED_RESEND);
        }
    }
}

/// One `vibe.api_key.*` event: never the key, the provider, the env var or free text.
fn record(app: &App, name: &'static str, properties: Value) {
    let state = &app.provider_key;
    let trigger = match state.then {
        Then::Pick { .. } => "model_picker",
        Then::Chat => "failed_turn",
    };
    let mut properties = crate::model_selection::with_base(properties);
    properties.insert("prompt_id".to_owned(), state.prompt_id.clone().into());
    properties.insert("trigger".to_owned(), trigger.into());
    telemetry::record(app, name, properties);
}
