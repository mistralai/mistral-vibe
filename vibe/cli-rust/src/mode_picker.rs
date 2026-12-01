//! The mode picker: every approval policy Shift+Tab cycles; Enter switches the session and saves it as `default_approval_policy`, `s` switches this session only.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent};
use serde_json::Value;

use crate::app::{App, Severity};
use crate::config_write::Scope;
use crate::option_list::{MultiAction, OptionList};
use crate::server::Client;

const DEFAULT_PATH: &str = "/default_approval_policy";

/// While open the picker replaces the input box.
#[derive(Default)]
pub struct ModePicker {
    pub open: bool,
    pub list: OptionList<MultiAction>,
    /// The mode Enter saves as the default once the session's switch to it succeeds.
    pub pending_default: Option<String>,
}

/// A `default_approval_policy` write's server answer, applied on the main thread.
pub enum Event {
    Saved(Value, String),
    Failed(String),
}

/// Open highlighted on the mode the composer shows, once the session can switch.
pub fn open(app: &mut App) {
    if !ready(app) {
        return;
    }
    let shown = &crate::agents::displayed(app).name;
    let index = app
        .agents
        .policies
        .iter()
        .position(|policy| &policy.name == shown)
        .unwrap_or(0);
    app.mode_picker.list = OptionList::new(index);
    app.mode_picker.open = !app.agents.policies.is_empty();
}

/// Whether a switch can run now; when not, say so.
fn ready(app: &mut App) -> bool {
    if app.session.session_id.is_some() && !app.agents.installing {
        return true;
    }
    let text = "The session is not ready yet; try again in a moment.";
    crate::ui::notice::show(app, Severity::Warning, text, 4);
    false
}

pub fn cancel(app: &mut App) {
    app.mode_picker.open = false;
}

pub fn navigate(app: &mut App, down: bool) {
    let len = app.agents.policies.len();
    app.mode_picker.list.step(down, len, true, |_| true);
}

/// Whether row `index` is the mode the session runs, and whether it is the saved default.
pub fn marks(app: &App, index: usize) -> (bool, bool) {
    let Some(policy) = app.agents.policies.get(index) else {
        return (false, false);
    };
    let current = crate::agents::displayed(app).name == policy.name;
    let default = app.session.startup_config.default_approval_policy == policy.name;
    (current, default)
}

fn highlighted(app: &App) -> Option<String> {
    let policies = &app.agents.policies;
    let policy = policies.get(app.mode_picker.list.selected())?;
    Some(policy.name.clone())
}

/// Switch to the highlighted mode: Enter also saves it as the default for new sessions, `s` keeps it to this session.
pub fn select(app: &mut App, client: &Arc<Client>, scope: Scope) {
    let Some(name) = highlighted(app) else {
        return;
    };
    app.mode_picker.open = false;
    // The switch and the saved default land together or not at all.
    if !ready(app) {
        return;
    }
    app.mode_picker.pending_default = None;
    // Only the policy the server runs counts as applied; a switch still in flight may be refused.
    let running = app.agents.desired.is_none() && app.agents.active_policy.name == name;
    let in_flight = app.agents.desired.as_deref() == Some(name.as_str());
    if !running && !in_flight {
        app.agents.refused = None;
        crate::agents::request(app, client, name.clone());
    }
    match (scope, running) {
        (Scope::Session, _) => {}
        (Scope::Saved, true) => save_default(app, client, name),
        // The write's runtime must not land before the switch it would repaint.
        (Scope::Saved, false) => app.mode_picker.pending_default = Some(name),
    }
}

/// A settled switch: save the default Enter asked for once the session runs it; a refused switch saves nothing.
pub fn switched(app: &mut App, client: &Arc<Client>, target: &str, applied: bool) {
    if app.mode_picker.pending_default.as_deref() != Some(target) {
        return;
    }
    let Some(name) = app.mode_picker.pending_default.take() else {
        return;
    };
    if applied {
        save_default(app, client, name);
    }
}

fn save_default(app: &mut App, client: &Arc<Client>, name: String) {
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let client = client.clone();
    let label = label(app, &name);
    crate::ui_event::spawn(app, async move {
        let ops = vec![crate::config_write::set_op(DEFAULT_PATH, name)];
        match crate::config_write::write(&client, &session_id, ops, "mode picker default").await {
            Ok(runtime) => Event::Saved(runtime, format!("Default mode: {label}")),
            Err(error) => Event::Failed(format!("Failed to save the default mode: {error}")),
        }
    });
}

fn label(app: &App, name: &str) -> String {
    let policies = &app.agents.policies;
    let policy = policies.iter().find(|policy| policy.name == name);
    policy.map_or_else(|| name.to_owned(), |p| p.display_name.to_lowercase())
}

pub fn apply_event(app: &mut App, event: Event) {
    match event {
        Event::Saved(runtime, message) => {
            crate::event_handler::apply_runtime_value(app, &runtime);
            crate::ui::notice::show(app, Severity::Information, &message, 4);
        }
        Event::Failed(message) => crate::notices::inline(app, Severity::Error, &message),
    }
}

/// The picker owns keys while open.
pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    if !key.modifiers.is_empty() {
        return;
    }
    match key.code {
        KeyCode::Esc => cancel(app),
        KeyCode::Up | KeyCode::Char('k') => navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => navigate(app, true),
        KeyCode::Enter => select(app, client, Scope::Saved),
        KeyCode::Char('s') => select(app, client, Scope::Session),
        _ => {}
    }
}
