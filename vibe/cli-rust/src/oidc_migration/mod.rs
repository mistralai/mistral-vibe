//! Interactive TUI OIDC migration prompt (soft and forced modes) from a legacy Vibe API key.

pub mod cache;
mod flow;
mod input;
mod outcome;
mod reconcile;
mod tenant;

use std::io::IsTerminal;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};

use crate::app::App;
use crate::clock::UiInstant;
use crate::focus::Focus;
use crate::option_list::{OptionList, OptionView, SingleAction};
use crate::server::Client;
use crate::setup::auth::oidc::OidcCancel;
use crate::setup::auth::sign_in_flow::{OidcFallbackReason, SignInEvent};
use crate::setup::auth::tenant_picker::TenantPicker;
use crate::telemetry;

pub use flow::apply_event;
pub use input::{
    choose, dismiss_for_paste, dismiss_for_typing, handle_key, mouse, paste, snooze, wheel,
};
pub use outcome::{
    account_is_payg, is_unavailable_failure, server_migration_mode, server_offers_migration,
    MigrationMode, MISMATCH_BYPASS_THRESHOLD, UNAVAILABLE_BYPASS_THRESHOLD,
};
use reconcile::ExitCancel;
pub use reconcile::{apply_bypass_reconciled, await_exit, await_exit_cancel, BypassReconciled};

/// Number of choices on the prompt screen.
pub const CHOICE_COUNT: usize = 1;
/// Default selection is index 0; the input guard absorbs accidental Enter/Esc on open.
pub const DEFAULT_CHOICE: usize = 0;
/// Brief grace period after opening during which Enter and Esc are ignored.
pub const INPUT_GUARD: Duration = Duration::from_millis(400);
/// Longer arming grace period when a deferred forced prompt opens mid-session after a turn.
pub const DEFERRED_INPUT_GUARD: Duration = Duration::from_millis(1200);

/// Background OIDC sign-in event forwarded to the main event loop.
pub struct Event {
    pub generation: u64,
    pub event: SignInEvent,
}

/// Live state while OIDC sign-in runs inside the migration bottom app.
#[derive(Default)]
pub struct SignInView {
    pub is_device_flow: bool,
    pub finishing: bool,
    pub sign_in_url: Option<String>,
    pub verification_uri: Option<String>,
    pub verification_uri_complete: Option<String>,
    pub user_code: Option<String>,
    pub fallback_reason: Option<OidcFallbackReason>,
    pub status: String,
}

impl SignInView {
    /// Whether the user can switch this in-flight browser OIDC attempt to device-code flow.
    pub fn can_switch_to_device_flow(&self) -> bool {
        !self.is_device_flow && !self.finishing && self.sign_in_url.is_some()
    }
}

/// State while the user picks an organization and workspace after OIDC sign-in.
#[derive(Default)]
pub struct SelectTenantView {
    pub attempt_id: String,
    pub picker: TenantPicker,
    pub submitting: bool,
    pub storage_notice: Option<String>,
}

#[derive(Default)]
pub enum Phase {
    #[default]
    Prompt,
    SigningIn(SignInView),
    SelectTenant(Box<SelectTenantView>),
}

/// Bottom-app state for the OIDC migration prompt.
#[derive(Default)]
pub struct OidcMigrationApp {
    pub open: bool,
    pub offered_this_session: bool,
    pub pending_forced: bool,
    pub deferred_open: bool,
    pub mode: MigrationMode,
    pub is_payg_plan: bool,
    pub phase: Phase,
    pub retry_message: Option<String>,
    pub list: OptionList<SingleAction>,
    pub opened_at: Option<UiInstant>,
    pub generation: u64,
    pub cancel: Option<OidcCancel>,
    pub consecutive_unavailable_failures: u8,
    pub consecutive_account_mismatches: u8,
    pub exit_recorded: bool,
    pub pending_exit_cancel: Option<ExitCancel>,
}

impl OidcMigrationApp {
    /// Whether the mandatory forced migration prompt is currently blocking the session.
    pub const fn is_forced_open(&self) -> bool {
        self.open && self.mode.is_forced()
    }

    pub fn active_list(&self) -> &dyn OptionView {
        match &self.phase {
            Phase::SelectTenant(view) => view.picker.active_list(),
            _ => &self.list,
        }
    }

    pub fn list_at(&self, at: (u16, u16)) -> &dyn OptionView {
        match &self.phase {
            Phase::SelectTenant(view) => view.picker.list_at(at),
            _ => &self.list,
        }
    }
}

/// Whether `now` is still within a post-open input guard window of `guard`.
pub fn is_input_guarded_with(
    opened_at: Option<UiInstant>,
    guard: Duration,
    now: UiInstant,
) -> bool {
    opened_at.is_some_and(|at| now.duration_since(at) < guard)
}

/// Whether `now` is still within the default post-open input guard window.
pub fn is_input_guarded_at(opened_at: Option<UiInstant>, now: UiInstant) -> bool {
    is_input_guarded_with(opened_at, INPUT_GUARD, now)
}

/// Whether prompt input is currently ignored to absorb keystrokes typed as the overlay opens.
pub fn input_guarded(app: &App) -> bool {
    let guard = if app.oidc_migration.deferred_open {
        DEFERRED_INPUT_GUARD
    } else {
        INPUT_GUARD
    };
    is_input_guarded_with(app.oidc_migration.opened_at, guard, crate::clock::now())
}

fn can_open_forced_now(app: &App) -> bool {
    !app.oidc_recovery.open
        && !app.provider_key.open
        && app.session.active_turn_id.is_none()
        && app.queue.is_empty()
}

/// Pure eligibility gate combining server signal, session freshness, TTY, and local suppression.
pub fn should_offer(app: &App, account: &Value, is_terminal: bool, now_unix: i64) -> bool {
    let Some(mode) = server_migration_mode(account) else {
        return false;
    };
    if !is_terminal || app.oidc_migration.offered_this_session {
        return false;
    }
    if mode.is_forced() {
        return can_open_forced_now(app);
    }
    app.session.fresh_for_oidc_migration
        && !app.view.transcript.has_server_entries()
        && app.session.active_turn_id.is_none()
        && app.queue.is_empty()
        && app.focus() == Focus::Composer
        && app.chat_input.input.is_empty()
        && !cache::is_suppressed(now_unix)
}

fn open_prompt(app: &mut App, mode: MigrationMode, is_payg_plan: bool, deferred: bool) {
    app.oidc_migration.generation = app.oidc_migration.generation.wrapping_add(1);
    app.oidc_migration.pending_forced = false;
    app.oidc_migration.open = true;
    app.oidc_migration.deferred_open = deferred;
    app.oidc_migration.offered_this_session = true;
    app.oidc_migration.mode = mode;
    app.oidc_migration.is_payg_plan = is_payg_plan;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.retry_message = None;
    app.oidc_migration.consecutive_unavailable_failures = 0;
    app.oidc_migration.consecutive_account_mismatches = 0;
    app.oidc_migration.exit_recorded = false;
    app.oidc_migration.pending_exit_cancel = None;
    app.oidc_migration.list.select(DEFAULT_CHOICE);
    app.oidc_migration.opened_at = Some(crate::clock::now());
    telemetry::record(
        app,
        telemetry::event::OIDC_MIGRATION_PROMPT_SHOWN,
        telemetry::bmap(json!({ "mode": mode.as_wire() })),
    );
}

/// Open the prompt once after post-ready `account/read` if all gates pass, or defer forced mode until idle.
pub fn maybe_open(app: &mut App, account: &Value) {
    let Some(mode) = server_migration_mode(account) else {
        app.oidc_migration.pending_forced = false;
        return;
    };
    let is_terminal = std::io::stdin().is_terminal() && std::io::stdout().is_terminal();
    if should_offer(app, account, is_terminal, crate::utils::now_unix()) {
        open_prompt(app, mode, account_is_payg(account), false);
    } else if mode.is_forced() && is_terminal && !app.oidc_migration.offered_this_session {
        app.oidc_migration.pending_forced = true;
    } else if !mode.is_forced() {
        app.oidc_migration.pending_forced = false;
    }
}

/// Open a deferred forced migration prompt once active work and recovery/key prompts have cleared.
pub fn maybe_open_pending_forced(app: &mut App) {
    if app.oidc_migration.pending_forced
        && !app.oidc_migration.offered_this_session
        && !app.server_closed
        && can_open_forced_now(app)
    {
        open_prompt(app, MigrationMode::Forced, false, true);
    }
}

/// Cancel an in-flight OIDC migration attempt, reconcile a tenant picker, or record a forced-prompt quit on exit.
pub fn cancel_for_exit(app: &mut App, client: &Arc<Client>) {
    if !app.oidc_migration.open || app.oidc_migration.exit_recorded {
        return;
    }
    match app.oidc_migration.phase {
        Phase::SigningIn(_) => {
            app.oidc_migration.exit_recorded = true;
            flow::cancel_for_exit(app);
        }
        Phase::SelectTenant(_) => {
            app.oidc_migration.exit_recorded = true;
            reconcile::abandon_for_exit(app, client);
        }
        Phase::Prompt if app.oidc_migration.mode.is_forced() => {
            app.oidc_migration.exit_recorded = true;
            outcome::record_action(app, "quit");
        }
        Phase::Prompt => {}
    }
}

pub(super) fn close(app: &mut App) {
    app.oidc_migration.pending_forced = false;
    app.oidc_migration.open = false;
    app.oidc_migration.deferred_open = false;
    app.oidc_migration.opened_at = None;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.retry_message = None;
    app.oidc_migration.cancel = None;
    app.oidc_migration.consecutive_unavailable_failures = 0;
    app.oidc_migration.consecutive_account_mismatches = 0;
    app.oidc_migration.exit_recorded = false;
    app.oidc_migration.pending_exit_cancel = None;
}
