//! Prompt exit actions, URL/clipboard helpers, and telemetry for OIDC recovery.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;

use crate::app::{App, Severity};
use crate::clipboard;
use crate::external_url;
use crate::telemetry;
use crate::transcript::local;

use super::{close, Phase, RecoveryReason};

pub(super) const COMPLETED_NOTICE_SECS: u64 = 4;

/// Dismiss the prompt without touching local credentials.
pub fn dismiss(app: &mut App) {
    let expired = app.oidc_recovery.reason == RecoveryReason::ExpiredSignIn;
    app.oidc_recovery.generation = app.oidc_recovery.generation.wrapping_add(1);
    record_outcome(app, "dismissed", None, None);
    close(app);
    if expired {
        crate::ui::notice::show(
            app,
            Severity::Information,
            "Dismissed — run /login anytime to sign in",
            COMPLETED_NOTICE_SECS,
        );
    }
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

pub(super) fn enter_api_key(app: &mut App) {
    app.oidc_recovery.generation = app.oidc_recovery.generation.wrapping_add(1);
    record_outcome(app, "entered_api_key", None, None);
    close(app);
    crate::provider_key::ask_for_mistral(app);
}

/// Cancel an in-flight sign-in cleanly, leaving any local key untouched.
pub(super) fn cancel_sign_in(app: &mut App) {
    record_outcome(app, "cancelled", None, None);
    close(app);
    let id = format!("rs-oidc-recovery-{}", app.view.transcript.revision());
    local::add_warning(
        &mut app.view.transcript,
        &id,
        "Sign-in cancelled. Your existing credentials were left untouched.",
    );
}

pub(super) fn copy_active_link(app: &mut App) {
    let target = match &app.oidc_recovery.phase {
        Phase::SigningIn(view) => view
            .verification_uri_complete
            .as_deref()
            .or(view.sign_in_url.as_deref())
            .or(view.verification_uri.as_deref())
            .map(str::to_owned),
        Phase::Prompt => None,
    };
    let Some(url) = target else {
        return;
    };
    let verified = clipboard::copy_to_clipboard(&url);
    crate::ui::notice::copied_as(
        app,
        "Sign-in URL copied to clipboard",
        "Sign-in URL copied",
        verified,
    );
}

pub(super) fn reopen_browser(app: &mut App) {
    let url = match &app.oidc_recovery.phase {
        Phase::SigningIn(view) if !view.is_device_flow => view.sign_in_url.clone(),
        _ => None,
    };
    if let Some(url) = url {
        external_url::open(&url);
    }
}

pub(super) fn record_action(app: &App, action: &str) {
    if app.oidc_recovery.reason.is_manual_login() {
        return;
    }
    telemetry::record(
        app,
        telemetry::event::OIDC_RECOVERY_PROMPT_ACTION,
        telemetry::bmap(json!({
            "action": action,
            "reason": app.oidc_recovery.reason.as_wire(),
        })),
    );
}

pub(super) fn record_outcome(
    app: &App,
    outcome: &str,
    error_type: Option<&str>,
    error_reason: Option<&str>,
) {
    if app.oidc_recovery.reason.is_manual_login() {
        return;
    }
    let mut props = json!({
        "reason": app.oidc_recovery.reason.as_wire(),
        "outcome": outcome,
    });
    if let Some(map) = props.as_object_mut() {
        if let Some(error_type) = error_type {
            map.insert("error_type".into(), json!(error_type));
        }
        if let Some(error_reason) = error_reason {
            map.insert("error_reason".into(), json!(error_reason));
        }
    }
    telemetry::record(
        app,
        telemetry::event::OIDC_RECOVERY_OUTCOME,
        telemetry::bmap(props),
    );
}
