//! Live OIDC sign-in event folding, cancellation, and forced outage bypass.

use std::sync::Arc;

use crate::app::App;
use crate::server::{CliAuthMechanism, Client};
use crate::setup::auth::oidc;
use crate::setup::auth::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use crate::transcript::local;

use super::outcome::{
    finish_completed, finish_rolled_back, is_unavailable_failure,
    record_forced_unavailable_and_maybe_bypass, record_outcome, status_label,
    MISMATCH_BYPASS_THRESHOLD,
};
use super::{cache, close, reconcile, tenant, Event, Phase, SignInView, DEFAULT_CHOICE};

fn return_to_forced_prompt(app: &mut App, message: String) {
    app.oidc_migration.cancel = None;
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.list.select(DEFAULT_CHOICE);
    app.oidc_migration.deferred_open = false;
    app.oidc_migration.opened_at = None;
    app.oidc_migration.retry_message = Some(message);
}

/// Start the OIDC migration flow inside the bottom app.
pub(super) fn start_sign_in(app: &mut App, client: &Arc<Client>) {
    app.oidc_migration.retry_message = None;
    let Some(tx) = app.events.clone() else {
        if app.oidc_migration.mode.is_forced() {
            return_to_forced_prompt(
                app,
                "Sign-in unavailable. Press Enter to retry, or Ctrl+C to quit.".to_owned(),
            );
        } else {
            close(app);
        }
        return;
    };
    app.oidc_migration.generation = app.oidc_migration.generation.wrapping_add(1);
    let generation = app.oidc_migration.generation;
    app.oidc_migration.phase = Phase::SigningIn(SignInView {
        status: "Starting sign-in...".to_owned(),
        ..Default::default()
    });
    app.oidc_migration.cancel = Some(oidc::spawn_migration(client.clone(), tx, generation));
}

/// Cancel an in-flight sign-in: soft mode snoozes for 7 days; forced mode returns to the prompt.
pub(super) fn cancel_sign_in(app: &mut App) {
    record_outcome(app, "cancelled", None, None, None);
    if app.oidc_migration.mode.is_forced() {
        return_to_forced_prompt(
            app,
            "Sign-in cancelled. Press Enter to retry, or Ctrl+C to quit.".to_owned(),
        );
        return;
    }
    cache::record_cooldown(crate::utils::now_unix());
    close(app);
    let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
    local::add_command_status(
        &mut app.view.transcript,
        &id,
        "Sign-in cancelled. Continuing with your existing API key.",
    );
}

/// Cancel an in-flight sign-in during process exit, flushing telemetry and signalling server cancel.
pub(super) fn cancel_for_exit(app: &mut App) {
    record_outcome(app, "cancelled", None, None, None);
    if let Some(handle) = app.oidc_migration.cancel.take() {
        if let Some(done) = handle.cancel_and_take_done() {
            app.oidc_migration.pending_exit_cancel = Some(reconcile::ExitCancel::SignIn(done));
        }
    }
    app.oidc_migration.phase = Phase::Prompt;
}

/// Apply one streamed OIDC sign-in event on the main thread.
pub fn apply_event(app: &mut App, client: &Arc<Client>, event: Event) {
    if event.generation != app.oidc_migration.generation {
        return;
    }
    // Honor a completed server-side migration even if the user pressed Esc while the final poll was in flight.
    if let SignInEvent::OidcCompleted {
        cli_auth_mechanism,
        stored_api_key_removal,
        shell_api_key_preserved,
        storage_notice,
    } = event.event
    {
        apply_completed(
            app,
            client,
            cli_auth_mechanism,
            stored_api_key_removal,
            shell_api_key_preserved,
            storage_notice,
        );
        return;
    }
    if !app.oidc_migration.open {
        if let SignInEvent::OidcTenantSelectionRequired {
            attempt_id,
            storage_notice,
            ..
        } = event.event
        {
            tenant::reconcile_closed_selection(app, client, attempt_id, storage_notice);
        }
        return;
    }
    match event.event {
        SignInEvent::DeviceFlowStarted => {
            if let Phase::SigningIn(view) = &mut app.oidc_migration.phase {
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
            if let Phase::SigningIn(view) = &mut app.oidc_migration.phase {
                view.is_device_flow = true;
                view.verification_uri = Some(verification_uri);
                view.verification_uri_complete = verification_uri_complete;
                view.user_code = Some(user_code);
                view.fallback_reason = fallback_reason;
                view.status = "Waiting for authorization...".to_owned();
            }
        }
        SignInEvent::Started { sign_in_url } => {
            if let Phase::SigningIn(view) = &mut app.oidc_migration.phase {
                view.is_device_flow = false;
                view.sign_in_url = Some(sign_in_url);
                view.status = "Waiting for browser sign-in...".to_owned();
            }
        }
        SignInEvent::StatusChanged(status) => {
            if let Phase::SigningIn(view) = &mut app.oidc_migration.phase {
                view.status = status_label(&status, view.is_device_flow).to_owned();
            }
        }
        SignInEvent::Failed {
            message,
            error_type,
            error_reason,
        } if matches!(app.oidc_migration.phase, Phase::SigningIn(_)) => {
            apply_failed(app, client, message, error_type, error_reason);
        }
        SignInEvent::OidcTenantSelectionRequired {
            attempt_id,
            tenants,
            current,
            suggested,
            storage_notice,
        } if matches!(
            app.oidc_migration.phase,
            Phase::SigningIn(_) | Phase::Prompt
        ) =>
        {
            tenant::enter_select_tenant(
                app,
                attempt_id,
                tenants,
                current,
                suggested,
                storage_notice,
            );
        }
        SignInEvent::OidcTenantSelectionFailed { message }
            if matches!(app.oidc_migration.phase, Phase::SelectTenant(_)) =>
        {
            tenant::apply_selection_failed(app, client, message);
        }
        SignInEvent::Failed { .. }
        | SignInEvent::OidcTenantSelectionRequired { .. }
        | SignInEvent::OidcTenantSelectionFailed { .. }
        | SignInEvent::OidcCompleted { .. }
        | SignInEvent::Completed { .. } => {}
    }
}

fn apply_completed(
    app: &mut App,
    client: &Arc<Client>,
    cli_auth_mechanism: Option<CliAuthMechanism>,
    stored_api_key_removal: Option<StoredApiKeyRemoval>,
    shell_api_key_preserved: bool,
    storage_notice: Option<String>,
) {
    app.oidc_migration.generation = app.oidc_migration.generation.wrapping_add(1);
    let rolled_back = matches!(
        stored_api_key_removal,
        Some(StoredApiKeyRemoval::AccountMismatch)
    ) && cli_auth_mechanism == Some(CliAuthMechanism::ApiKey);
    if rolled_back {
        client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
        app.oidc_migration.consecutive_unavailable_failures = 0;
        record_outcome(app, "rolled_back", stored_api_key_removal, None, None);
        let forced = app.oidc_migration.mode.is_forced();
        if forced {
            app.oidc_migration.consecutive_account_mismatches = app
                .oidc_migration
                .consecutive_account_mismatches
                .saturating_add(1);
            if app.oidc_migration.consecutive_account_mismatches < MISMATCH_BYPASS_THRESHOLD {
                return_to_forced_prompt(
                    app,
                    "Sign-in resolved a different organization than your Vibe API key. Press Enter to retry with the Mistral account matching your API key, or Ctrl+C to quit.".to_owned(),
                );
                return;
            }
        }
        finish_rolled_back(app, client, forced);
        return;
    }
    client.set_cli_auth_mechanism(cli_auth_mechanism.unwrap_or(CliAuthMechanism::Oidc));
    record_outcome(app, "completed", stored_api_key_removal, None, None);
    close(app);
    app.whoami.clear();
    crate::post_ready::fetch(app, client);
    finish_completed(
        app,
        stored_api_key_removal,
        shell_api_key_preserved,
        storage_notice,
    );
}

fn apply_failed(
    app: &mut App,
    client: &Arc<Client>,
    message: String,
    error_type: Option<String>,
    error_reason: Option<String>,
) {
    let reason = error_reason.as_deref().or(error_type.as_deref());
    if app.oidc_migration.mode.is_forced() {
        if is_unavailable_failure(error_type.as_deref(), error_reason.as_deref()) {
            let warning = format!(
                "Mistral account sign-in is currently unavailable ({message}). Continuing this session with your existing API key; you will be prompted again next session."
            );
            if record_forced_unavailable_and_maybe_bypass(
                app,
                error_type.as_deref(),
                reason,
                &warning,
            ) {
                crate::post_ready::fetch(app, client);
                return;
            }
        } else if matches!(error_type.as_deref(), Some("access_denied"))
            || matches!(error_reason.as_deref(), Some("access_denied"))
        {
            app.oidc_migration.consecutive_unavailable_failures = 0;
        }
        record_outcome(app, "failed", None, error_type.as_deref(), reason);
        return_to_forced_prompt(
            app,
            format!(
                "Sign-in did not complete ({message}). Press Enter to retry, or Ctrl+C to quit."
            ),
        );
        return;
    }
    record_outcome(app, "failed", None, error_type.as_deref(), reason);
    cache::record_cooldown(crate::utils::now_unix());
    close(app);
    let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
    local::add_warning(
        &mut app.view.transcript,
        &id,
        &format!("Sign-in did not complete ({message}). Continuing with your existing API key."),
    );
}
