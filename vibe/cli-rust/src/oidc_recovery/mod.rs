//! Interactive TUI 401 -> OIDC sign-in recovery prompt for eligible CLI sessions.

mod flow;

use std::io::IsTerminal;
use std::sync::Arc;
use std::time::Duration;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::{json, Value};

use crate::app::App;
use crate::clock::UiInstant;
use crate::focus::Focus;
use crate::option_list::{OptionList, SingleAction};
use crate::server::{Client, PublicTurn};
use crate::setup::auth::oidc::OidcCancel;
use crate::setup::auth::sign_in_flow::{OidcFallbackReason, SignInEvent};
use crate::telemetry;

pub use flow::{apply_event, dismiss, start_manual_login};

/// Brief grace period after opening during which Enter, Esc, arrows, and clicks are ignored.
pub const INPUT_GUARD: Duration = Duration::from_millis(400);

/// Server-classified reason for offering 401 -> OIDC sign-in recovery, or manual `/login`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum RecoveryReason {
    #[default]
    StoredApiKey,
    ExpiredSignIn,
    ManualLogin,
}

impl RecoveryReason {
    /// Parse the server's additive `oidcRecovery` wire value (ADR 0014).
    pub fn from_wire(value: &str) -> Option<Self> {
        match value {
            "stored_api_key" => Some(Self::StoredApiKey),
            "expired_sign_in" => Some(Self::ExpiredSignIn),
            _ => None,
        }
    }

    /// Closed-vocabulary wire string used in telemetry (ADR 0008).
    pub fn as_wire(self) -> &'static str {
        match self {
            Self::StoredApiKey => "stored_api_key",
            Self::ExpiredSignIn => "expired_sign_in",
            Self::ManualLogin => "manual_login",
        }
    }

    /// Whether the flow was started directly by the user via `/login`.
    pub fn is_manual_login(self) -> bool {
        matches!(self, Self::ManualLogin)
    }
}

/// Number of choices shown on the prompt screen for `reason`.
pub fn choice_count(reason: RecoveryReason) -> usize {
    match reason {
        RecoveryReason::StoredApiKey => 2,
        RecoveryReason::ExpiredSignIn | RecoveryReason::ManualLogin => 1,
    }
}

/// Background OIDC sign-in event forwarded to the main event loop.
pub struct Event {
    pub generation: u64,
    pub event: SignInEvent,
}

/// Live state while OIDC sign-in runs inside the recovery bottom app.
#[derive(Default)]
pub struct SignInView {
    pub is_device_flow: bool,
    pub sign_in_url: Option<String>,
    pub verification_uri: Option<String>,
    pub verification_uri_complete: Option<String>,
    pub user_code: Option<String>,
    pub fallback_reason: Option<OidcFallbackReason>,
    pub status: String,
}

#[derive(Default)]
pub enum Phase {
    #[default]
    Prompt,
    SigningIn(SignInView),
}

/// Bottom-app state for the 401 -> OIDC sign-in recovery prompt.
#[derive(Default)]
pub struct OidcRecoveryApp {
    pub open: bool,
    pub reason: RecoveryReason,
    pub phase: Phase,
    pub list: OptionList<SingleAction>,
    pub opened_at: Option<UiInstant>,
    pub generation: u64,
    pub cancel: Option<OidcCancel>,
    pub offered_from_account: bool,
    pub opened_from_account: bool,
}

/// Whether `now` is still within the post-open input guard window.
pub fn is_input_guarded_at(opened_at: Option<UiInstant>, now: UiInstant) -> bool {
    opened_at.is_some_and(|at| now.duration_since(at) < INPUT_GUARD)
}

/// Whether prompt input is currently ignored to absorb keystrokes typed as the overlay opens.
pub fn input_guarded(app: &App) -> bool {
    is_input_guarded_at(app.oidc_recovery.opened_at, crate::clock::now())
}

/// Extract a recovery reason from a failed turn, if the server marked it eligible.
pub fn recovery_reason_from_turn(turn: &PublicTurn) -> Option<RecoveryReason> {
    if turn.status() != Some("failed") {
        return None;
    }
    turn.error
        .oidc_recovery
        .as_deref()
        .and_then(RecoveryReason::from_wire)
}

/// Extract a recovery reason from an eligible `account/read` payload.
pub fn recovery_reason_from_account(account: &Value) -> Option<RecoveryReason> {
    let status = account.get("status").and_then(Value::as_str)?;
    let reason = account
        .get("oidcRecovery")
        .and_then(Value::as_str)
        .and_then(RecoveryReason::from_wire)?;
    match (status, reason) {
        ("unauthorized", _) => Some(reason),
        ("unavailable" | "missing_key", RecoveryReason::ExpiredSignIn) => Some(reason),
        _ => None,
    }
}

/// Whether the recovery prompt may open right now on this surface.
pub fn should_open(app: &App, is_terminal: bool) -> bool {
    is_terminal
        && !app.oidc_recovery.open
        && app.focus() == Focus::Composer
        && app.chat_input.input.is_empty()
}

/// Open the recovery prompt for an eligible failed turn; returns true when opened.
pub fn maybe_open_from_turn(app: &mut App, turn: &PublicTurn) -> bool {
    let is_terminal = std::io::stdin().is_terminal() && std::io::stdout().is_terminal();
    maybe_open_from_turn_with_tty(app, turn, is_terminal)
}

/// Testable entry point for turn-triggered recovery with an explicit TTY flag.
pub fn maybe_open_from_turn_with_tty(app: &mut App, turn: &PublicTurn, is_terminal: bool) -> bool {
    let Some(reason) = recovery_reason_from_turn(turn) else {
        return false;
    };
    open_with_tty(app, reason, is_terminal)
}

/// Open the recovery prompt once for an eligible unauthorized `account/read`.
pub fn maybe_open_from_account(app: &mut App, account: &Value) -> bool {
    let is_terminal = std::io::stdin().is_terminal() && std::io::stdout().is_terminal();
    maybe_open_from_account_with_tty(app, account, is_terminal)
}

/// Testable entry point for account-triggered recovery with an explicit TTY flag.
pub fn maybe_open_from_account_with_tty(app: &mut App, account: &Value, is_terminal: bool) -> bool {
    if app.oidc_recovery.offered_from_account {
        return false;
    }
    let Some(reason) = recovery_reason_from_account(account) else {
        return false;
    };
    if open_with_tty(app, reason, is_terminal) {
        app.oidc_recovery.offered_from_account = true;
        app.oidc_recovery.opened_from_account = true;
        return true;
    }
    false
}

fn open_with_tty(app: &mut App, reason: RecoveryReason, is_terminal: bool) -> bool {
    if !should_open(app, is_terminal) {
        return false;
    }
    open_with_reason(app, reason);
    true
}

/// Open the recovery prompt directly with `reason` (used by runtime and unit tests).
pub fn open_with_reason(app: &mut App, reason: RecoveryReason) {
    app.oidc_recovery.open = true;
    app.oidc_recovery.reason = reason;
    app.oidc_recovery.phase = Phase::Prompt;
    app.oidc_recovery.list.select(0);
    app.oidc_recovery.opened_at = Some(crate::clock::now());
    app.oidc_recovery.cancel = None;
    app.oidc_recovery.opened_from_account = false;
    telemetry::record(
        app,
        telemetry::event::OIDC_RECOVERY_PROMPT_SHOWN,
        telemetry::bmap(json!({ "reason": reason.as_wire() })),
    );
}

/// Close the prompt when the user starts typing so the key reaches the composer.
pub fn dismiss_for_typing(app: &mut App, key: &KeyEvent) -> bool {
    if !matches!(app.oidc_recovery.phase, Phase::Prompt) {
        return false;
    }
    let printable = matches!(key.code, KeyCode::Char(c) if !c.is_control())
        && !key
            .modifiers
            .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER);
    if !printable {
        return false;
    }
    dismiss(app);
    true
}

/// Close the prompt when the user pastes text so it reaches the composer.
pub fn dismiss_for_paste(app: &mut App) -> bool {
    if !matches!(app.oidc_recovery.phase, Phase::Prompt) {
        return false;
    }
    dismiss(app);
    true
}

/// Handle a key press while `Focus::OidcRecovery` is active.
pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    let plain = key.modifiers.is_empty();
    match &app.oidc_recovery.phase {
        Phase::Prompt => {
            if input_guarded(app) {
                return;
            }
            let count = choice_count(app.oidc_recovery.reason);
            match key.code {
                KeyCode::Up if count > 1 => {
                    app.oidc_recovery.list.step(false, count, true, |_| true);
                }
                KeyCode::Down if count > 1 => {
                    app.oidc_recovery.list.step(true, count, true, |_| true);
                }
                KeyCode::Enter if key.modifiers == KeyModifiers::NONE => {
                    choose(app, client, app.oidc_recovery.list.selected());
                }
                KeyCode::Esc => dismiss(app),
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

/// Act on choice index: 0 = Sign in with Mistral, 1 = Enter a new API key (stored_api_key only).
pub fn choose(app: &mut App, client: &Arc<Client>, index: usize) {
    match index {
        0 => flow::start_sign_in(app, client),
        1 if app.oidc_recovery.reason == RecoveryReason::StoredApiKey => flow::enter_api_key(app),
        _ => {}
    }
}

/// Handle mouse click selection on the prompt list.
pub fn select(app: &mut App, client: &Arc<Client>) {
    if matches!(app.oidc_recovery.phase, Phase::Prompt) && !input_guarded(app) {
        choose(app, client, app.oidc_recovery.list.selected());
    }
}

pub(super) fn close(app: &mut App) {
    app.oidc_recovery.open = false;
    app.oidc_recovery.opened_at = None;
    app.oidc_recovery.cancel = None;
}
