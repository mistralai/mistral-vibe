//! Live OIDC sign-in event folding and cancellation for 401 recovery.

use std::sync::Arc;

use serde_json::json;

use crate::app::{App, Severity};
use crate::clipboard;
use crate::external_url;
use crate::server::{CliAuthMechanism, Client};
use crate::setup::auth::oidc;
use crate::setup::auth::sign_in_flow::{SignInEvent, SignInStatus};
use crate::telemetry;
use crate::transcript::local;

use super::{close, Event, Phase, RecoveryReason, SignInView};

const COMPLETED_NOTICE_SECS: u64 = 4;

/// Start the OIDC sign-in recovery flow inside the bottom app.
pub(super) fn start_sign_in(app: &mut App, client: &Arc<Client>) {
    begin_sign_in(app, client, false);
}

/// Start an interactive `/login` OIDC sign-in flow directly in the bottom app.
pub fn start_manual_login(app: &mut App, client: &Arc<Client>) {
    app.oidc_recovery.open = true;
    app.oidc_recovery.reason = RecoveryReason::ManualLogin;
    app.oidc_recovery.opened_at = None;
    app.oidc_recovery.opened_from_account = false;
    begin_sign_in(app, client, true);
}

fn begin_sign_in(app: &mut App, client: &Arc<Client>, manual_login: bool) {
    let Some(tx) = app.events.clone() else {
        close(app);
        return;
    };
    app.oidc_recovery.generation = app.oidc_recovery.generation.wrapping_add(1);
    let generation = app.oidc_recovery.generation;
    app.oidc_recovery.phase = Phase::SigningIn(SignInView {
        status: "Starting sign-in...".to_owned(),
        ..Default::default()
    });
    let trigger = if manual_login { "login" } else { "recovery" };
    app.oidc_recovery.cancel = Some(oidc::spawn_recovery(
        client.clone(),
        tx,
        generation,
        trigger,
    ));
}

/// Dismiss the prompt without touching local credentials.
pub fn dismiss(app: &mut App) {
    let expired = app.oidc_recovery.reason == RecoveryReason::ExpiredSignIn;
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

pub(super) fn enter_api_key(app: &mut App) {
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

/// Apply one streamed OIDC sign-in event on the main thread.
pub fn apply_event(app: &mut App, client: &Arc<Client>, event: Event) {
    if event.generation != app.oidc_recovery.generation {
        return;
    }
    // Honor a completed server-side sign-in even if Esc raced with the final poll.
    if let SignInEvent::OidcCompleted {
        cli_auth_mechanism,
        storage_notice,
        ..
    } = event.event
    {
        let manual_login = app.oidc_recovery.reason.is_manual_login();
        let from_account = app.oidc_recovery.opened_from_account;
        app.oidc_recovery.generation = app.oidc_recovery.generation.wrapping_add(1);
        client.set_cli_auth_mechanism(cli_auth_mechanism.unwrap_or(CliAuthMechanism::Oidc));
        app.oidc_recovery.offered_from_account = false;
        app.oidc_recovery.opened_from_account = false;
        app.oidc_migration.pending_forced = false;
        record_outcome(app, "completed", None, None);
        close(app);
        app.whoami.clear();
        crate::post_ready::fetch(app, client);
        let id = format!("rs-oidc-recovery-{}", app.view.transcript.revision());
        let status_msg = if manual_login || from_account {
            "Signed in with your Mistral account."
        } else {
            "Signed in with your Mistral account. Send your message again."
        };
        local::add_command_status(&mut app.view.transcript, &id, status_msg);
        if let Some(notice) = storage_notice {
            local::add_warning(&mut app.view.transcript, &format!("{id}-storage"), &notice);
        }
        crate::ui::notice::show(
            app,
            Severity::Information,
            "Signed in with Mistral account",
            COMPLETED_NOTICE_SECS,
        );
        return;
    }
    if !app.oidc_recovery.open || !matches!(app.oidc_recovery.phase, Phase::SigningIn(_)) {
        return;
    }
    match event.event {
        SignInEvent::DeviceFlowStarted => {
            if let Phase::SigningIn(view) = &mut app.oidc_recovery.phase {
                view.is_device_flow = true;
                view.status = "Starting device sign-in...".to_owned();
            }
        }
        SignInEvent::DeviceCodeReady {
            verification_uri,
            verification_uri_complete,
            user_code,
            fallback_reason,
        } => {
            if let Phase::SigningIn(view) = &mut app.oidc_recovery.phase {
                view.is_device_flow = true;
                view.verification_uri = Some(verification_uri);
                view.verification_uri_complete = verification_uri_complete;
                view.user_code = Some(user_code);
                view.fallback_reason = fallback_reason;
                view.status = "Waiting for authorization...".to_owned();
            }
        }
        SignInEvent::Started { sign_in_url } => {
            if let Phase::SigningIn(view) = &mut app.oidc_recovery.phase {
                view.is_device_flow = false;
                view.sign_in_url = Some(sign_in_url);
                view.status = "Waiting for browser sign-in...".to_owned();
            }
        }
        SignInEvent::StatusChanged(status) => {
            if let Phase::SigningIn(view) = &mut app.oidc_recovery.phase {
                view.status = status_label(&status, view.is_device_flow).to_owned();
            }
        }
        SignInEvent::Failed {
            message,
            error_type,
            error_reason,
        } => {
            let manual_login = app.oidc_recovery.reason.is_manual_login();
            record_outcome(
                app,
                "failed",
                error_type.as_deref(),
                error_reason.as_deref().or(error_type.as_deref()),
            );
            close(app);
            let id = format!("rs-oidc-recovery-{}", app.view.transcript.revision());
            let warning = if manual_login && message.contains("vibe --setup") {
                message
            } else {
                format!(
                    "Sign-in did not complete ({message}). Your existing credentials were left untouched."
                )
            };
            local::add_warning(&mut app.view.transcript, &id, &warning);
        }
        SignInEvent::OidcCompleted { .. }
        | SignInEvent::Completed { .. }
        | SignInEvent::OidcTenantSelectionRequired { .. }
        | SignInEvent::OidcTenantSelectionFailed { .. } => {}
    }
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

fn status_label(status: &SignInStatus, is_device_flow: bool) -> &'static str {
    match status {
        SignInStatus::OpeningBrowser => "Opening your browser...",
        SignInStatus::Waiting if is_device_flow => "Waiting for authorization...",
        SignInStatus::Waiting => "Waiting for browser sign-in...",
        SignInStatus::Exchanging => "Completing sign-in...",
        SignInStatus::Completed => "Sign-in completed.",
    }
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
