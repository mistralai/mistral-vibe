//! Phase 1 interactive TUI soft-migration prompt from stored Vibe API key to OIDC.

pub mod cache;
mod flow;

use std::collections::BTreeMap;
use std::io::IsTerminal;
use std::sync::Arc;
use std::time::Duration;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::{json, Value};

use crate::app::App;
use crate::clock::UiInstant;
use crate::focus::Focus;
use crate::option_list::{OptionList, SingleAction};
use crate::server::Client;
use crate::setup::auth::oidc::OidcCancel;
use crate::setup::auth::sign_in_flow::SignInEvent;
use crate::telemetry;

pub use flow::apply_event;

/// Number of choices on the prompt screen.
pub const CHOICE_COUNT: usize = 1;
/// Default selection is `Switch now` (index 0); the 400 ms input guard absorbs accidental Enter/Esc on open.
pub const DEFAULT_CHOICE: usize = 0;
/// Brief grace period after opening during which Enter and Esc are ignored.
pub const INPUT_GUARD: Duration = Duration::from_millis(400);

/// Background OIDC sign-in event forwarded to the main event loop.
pub struct Event {
    pub generation: u64,
    pub event: SignInEvent,
}

/// Live state while OIDC sign-in runs inside the migration bottom app.
#[derive(Default)]
pub struct SignInView {
    pub is_device_flow: bool,
    pub sign_in_url: Option<String>,
    pub verification_uri: Option<String>,
    pub verification_uri_complete: Option<String>,
    pub user_code: Option<String>,
    pub status: String,
}

#[derive(Default)]
pub enum Phase {
    #[default]
    Prompt,
    SigningIn(SignInView),
}

/// Bottom-app state for the soft OIDC migration prompt.
#[derive(Default)]
pub struct OidcMigrationApp {
    pub open: bool,
    pub offered_this_session: bool,
    pub is_payg_plan: bool,
    pub phase: Phase,
    pub list: OptionList<SingleAction>,
    pub opened_at: Option<UiInstant>,
    pub generation: u64,
    pub cancel: Option<OidcCancel>,
}

/// Whether `now` is still within the post-open input guard window.
pub fn is_input_guarded_at(opened_at: Option<UiInstant>, now: UiInstant) -> bool {
    opened_at.is_some_and(|at| now.duration_since(at) < INPUT_GUARD)
}

/// Whether prompt input is currently ignored to absorb keystrokes typed as the overlay opens.
pub fn input_guarded(app: &App) -> bool {
    is_input_guarded_at(app.oidc_migration.opened_at, crate::clock::now())
}

/// Whether `account/read` flagged this CLI user as eligible for soft OIDC migration.
pub fn server_offers_migration(account: &Value) -> bool {
    account.get("offerOidcMigration").and_then(Value::as_bool) == Some(true)
}

/// Whether `account/read` describes an API (PAYG) plan rather than a Vibe chat plan.
pub fn account_is_payg(account: &Value) -> bool {
    account.pointer("/plan/kind").and_then(Value::as_str) == Some("api")
}

/// Pure eligibility gate combining server signal, session freshness, TTY, and local suppression.
pub fn should_offer(app: &App, account: &Value, is_terminal: bool, now_unix: i64) -> bool {
    is_terminal
        && !app.oidc_migration.offered_this_session
        && app.session.fresh_for_oidc_migration
        && !app.view.transcript.has_server_entries()
        && app.session.active_turn_id.is_none()
        && app.queue.is_empty()
        && app.focus() == Focus::Composer
        && app.chat_input.input.is_empty()
        && server_offers_migration(account)
        && !cache::is_suppressed(now_unix)
}

/// Open the prompt once after post-ready `account/read` if all gates pass.
pub fn maybe_open(app: &mut App, account: &Value) {
    if !should_offer(
        app,
        account,
        std::io::stdin().is_terminal() && std::io::stdout().is_terminal(),
        crate::utils::now_unix(),
    ) {
        return;
    }
    app.oidc_migration.open = true;
    app.oidc_migration.offered_this_session = true;
    app.oidc_migration.is_payg_plan = account_is_payg(account);
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.list.select(DEFAULT_CHOICE);
    app.oidc_migration.opened_at = Some(crate::clock::now());
    telemetry::record(
        app,
        telemetry::event::OIDC_MIGRATION_PROMPT_SHOWN,
        BTreeMap::new(),
    );
}

/// Close the prompt for this session when the user starts typing so the key reaches the composer.
pub fn dismiss_for_typing(app: &mut App, key: &KeyEvent) -> bool {
    if !matches!(app.oidc_migration.phase, Phase::Prompt) {
        return false;
    }
    let printable = matches!(key.code, KeyCode::Char(c) if !c.is_control())
        && !key
            .modifiers
            .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER);
    if !printable {
        return false;
    }
    close(app);
    true
}

/// Close the prompt for this session when the user pastes text so it reaches the composer.
pub fn dismiss_for_paste(app: &mut App) -> bool {
    if !matches!(app.oidc_migration.phase, Phase::Prompt) {
        return false;
    }
    close(app);
    true
}

/// Handle a key press while `Focus::OidcMigration` is active.
pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    let plain = key.modifiers.is_empty();
    match &app.oidc_migration.phase {
        Phase::Prompt => {
            if input_guarded(app) {
                return;
            }
            match key.code {
                KeyCode::Enter => choose(app, client, 0),
                KeyCode::Esc => snooze(app),
                _ => {}
            }
        }
        Phase::SigningIn(_) => match key.code {
            KeyCode::Esc => flow::cancel_sign_in(app),
            KeyCode::Char('c') if plain => flow::copy_active_link(app),
            KeyCode::Enter if key.modifiers == KeyModifiers::NONE => flow::reopen_browser(app),
            _ => {}
        },
    }
}

/// Act on choice index: 0 = Switch now.
pub fn choose(app: &mut App, client: &Arc<Client>, index: usize) {
    if index == 0 {
        record_action(app, "accept");
        flow::start_sign_in(app, client);
    }
}

/// Snooze the prompt for 7 days and close it.
pub fn snooze(app: &mut App) {
    record_action(app, "later");
    cache::record_cooldown(crate::utils::now_unix());
    close(app);
}

/// Handle mouse click selection on the prompt list.
pub fn select(app: &mut App, client: &Arc<Client>) {
    if matches!(app.oidc_migration.phase, Phase::Prompt) && !input_guarded(app) {
        choose(app, client, app.oidc_migration.list.selected());
    }
}

pub(super) fn close(app: &mut App) {
    app.oidc_migration.open = false;
    app.oidc_migration.opened_at = None;
    app.oidc_migration.cancel = None;
}

fn record_action(app: &mut App, action: &str) {
    telemetry::record(
        app,
        telemetry::event::OIDC_MIGRATION_PROMPT_ACTION,
        telemetry::bmap(json!({ "action": action })),
    );
}
