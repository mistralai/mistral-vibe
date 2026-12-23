//! Live OIDC sign-in event folding and flow switching for 401 recovery and `/login`.

use std::sync::Arc;

use crate::app::{App, Severity};
use crate::server::{CliAuthMechanism, Client};
use crate::setup::auth::oidc::{self, OidcCancel, OidcDone};
use crate::setup::auth::rpc::OidcFlow;
use crate::setup::auth::sign_in_flow::{SignInEvent, SignInStatus};
use crate::transcript::local;

use super::outcome::{record_action, record_outcome, COMPLETED_NOTICE_SECS};
use super::{close, Event, Phase, RecoveryReason, SignInView};

impl SignInView {
    /// Whether the user can switch this in-flight browser OIDC attempt to device-code flow.
    pub fn can_switch_to_device_flow(&self) -> bool {
        !self.is_device_flow && !self.finishing && self.sign_in_url.is_some()
    }
}

/// Start the OIDC sign-in recovery flow inside the bottom app.
pub(super) fn start_sign_in(app: &mut App, client: &Arc<Client>) {
    app.oidc_recovery.retry_message = None;
    let prev_done = take_prev_done(app);
    begin_sign_in(app, client, None, prev_done);
}

/// Start an interactive `/login` OIDC sign-in flow directly in the bottom app.
pub fn start_manual_login(app: &mut App, client: &Arc<Client>) {
    app.oidc_recovery.open = true;
    app.oidc_recovery.reason = RecoveryReason::ManualLogin;
    app.oidc_recovery.opened_at = None;
    app.oidc_recovery.opened_from_account = false;
    app.oidc_recovery.retry_message = None;
    let prev_done = take_prev_done(app);
    begin_sign_in(app, client, None, prev_done);
}

/// Cancel an in-flight browser recovery attempt and start an explicit device-code attempt.
pub(super) fn switch_to_device_flow(app: &mut App, client: &Arc<Client>) {
    if !matches!(
        &app.oidc_recovery.phase,
        Phase::SigningIn(view) if view.can_switch_to_device_flow()
    ) {
        return;
    }
    record_action(app, "switch_to_device");
    let prev_done = take_prev_done(app);
    begin_sign_in(app, client, Some(OidcFlow::Device), prev_done);
}

fn take_prev_done(app: &mut App) -> Option<OidcDone> {
    app.oidc_recovery
        .cancel
        .take()
        .and_then(OidcCancel::cancel_and_take_done)
}

fn begin_sign_in(
    app: &mut App,
    client: &Arc<Client>,
    flow: Option<OidcFlow>,
    prev_done: Option<OidcDone>,
) {
    let Some(tx) = app.events.clone() else {
        close(app);
        return;
    };
    app.oidc_recovery.generation = app.oidc_recovery.generation.wrapping_add(1);
    let generation = app.oidc_recovery.generation;
    let is_device = flow == Some(OidcFlow::Device);
    app.oidc_recovery.phase = Phase::SigningIn(SignInView {
        is_device_flow: is_device,
        status: if is_device {
            "Starting device sign-in...".to_owned()
        } else {
            "Starting sign-in...".to_owned()
        },
        ..Default::default()
    });
    let trigger = if app.oidc_recovery.reason.is_manual_login() {
        "login"
    } else {
        "recovery"
    };
    app.oidc_recovery.cancel = Some(oidc::spawn_recovery_with_trigger(
        client.clone(),
        tx,
        generation,
        flow,
        trigger,
        prev_done,
    ));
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
                view.finishing =
                    matches!(status, SignInStatus::Exchanging | SignInStatus::Completed);
                view.status = status_label(&status, view.is_device_flow).to_owned();
            }
        }
        SignInEvent::Failed {
            message,
            error_type,
            error_reason,
        } => {
            if error_reason.as_deref() == Some(oidc::CANCEL_TIMEOUT_REASON) {
                return_to_prompt(
                    app,
                    format!("{message} Press Enter to retry, or Esc to dismiss."),
                    true,
                );
                return;
            }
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

fn return_to_prompt(app: &mut App, message: String, keep_cancel: bool) {
    if !keep_cancel {
        app.oidc_recovery.cancel = None;
    }
    app.oidc_recovery.phase = Phase::Prompt;
    app.oidc_recovery.list.select(0);
    app.oidc_recovery.opened_at = None;
    app.oidc_recovery.retry_message = Some(message);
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
