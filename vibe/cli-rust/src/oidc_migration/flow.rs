//! Live OIDC sign-in event folding and cancellation for the migration prompt.

use std::sync::Arc;

use serde_json::json;

use crate::app::{App, Severity};
use crate::clipboard;
use crate::external_url;
use crate::server::{CliAuthMechanism, Client};
use crate::setup::auth::oidc;
use crate::setup::auth::sign_in_flow::{SignInEvent, SignInStatus, StoredApiKeyRemoval};
use crate::telemetry;
use crate::transcript::local;

use super::{cache, close, tenant, Event, Phase, SignInView};

const COMPLETED_NOTICE_SECS: u64 = 4;

/// Start the OIDC migration flow inside the bottom app.
pub(super) fn start_sign_in(app: &mut App, client: &Arc<Client>) {
    let Some(tx) = app.events.clone() else {
        close(app);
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

/// Cancel an in-flight sign-in, record a 7-day cooldown, and keep using the API key.
pub(super) fn cancel_sign_in(app: &mut App) {
    record_outcome(app, "cancelled", None, None, None);
    cache::record_cooldown(crate::utils::now_unix());
    close(app);
    let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
    local::add_command_status(
        &mut app.view.transcript,
        &id,
        "Sign-in cancelled. Continuing with your existing API key.",
    );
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
    } = event.event
    {
        app.oidc_migration.generation = app.oidc_migration.generation.wrapping_add(1);
        let rolled_back = matches!(
            stored_api_key_removal,
            Some(StoredApiKeyRemoval::AccountMismatch)
        ) && cli_auth_mechanism == Some(CliAuthMechanism::ApiKey);
        if rolled_back {
            client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
            cache::record_cooldown(crate::utils::now_unix());
            record_outcome(app, "rolled_back", stored_api_key_removal, None, None);
            close(app);
            let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
            let message = "Sign-in resolved a different organization than your API key, so Vibe stayed on your existing API key.";
            local::add_warning(&mut app.view.transcript, &id, message);
            crate::ui::notice::show(
                app,
                Severity::Warning,
                "Kept your existing API key (different organization)",
                COMPLETED_NOTICE_SECS,
            );
            return;
        }
        client.set_cli_auth_mechanism(cli_auth_mechanism.unwrap_or(CliAuthMechanism::Oidc));
        record_outcome(app, "completed", stored_api_key_removal, None, None);
        close(app);
        app.whoami.clear();
        crate::post_ready::fetch(app, client);
        let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
        let message = completed_message(stored_api_key_removal, shell_api_key_preserved);
        let is_warning = matches!(
            stored_api_key_removal,
            Some(
                StoredApiKeyRemoval::AccountMismatch
                    | StoredApiKeyRemoval::Unverified
                    | StoredApiKeyRemoval::Failed
                    | StoredApiKeyRemoval::Skipped
            )
        );
        let severity = if is_warning {
            local::add_warning(&mut app.view.transcript, &id, message);
            Severity::Warning
        } else {
            local::add_command_status(&mut app.view.transcript, &id, message);
            Severity::Information
        };
        crate::ui::notice::show(
            app,
            severity,
            "Switched to Mistral account sign-in (OIDC)",
            COMPLETED_NOTICE_SECS,
        );
        return;
    }
    if !app.oidc_migration.open {
        if let SignInEvent::OidcTenantSelectionRequired { attempt_id, .. } = event.event {
            tenant::reconcile_closed_selection(app, client, attempt_id);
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
        } => {
            if let Phase::SigningIn(view) = &mut app.oidc_migration.phase {
                view.is_device_flow = true;
                view.verification_uri = Some(verification_uri);
                view.verification_uri_complete = verification_uri_complete;
                view.user_code = Some(user_code);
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
        } => {
            record_outcome(
                app,
                "failed",
                None,
                error_type.as_deref(),
                error_reason.as_deref().or(error_type.as_deref()),
            );
            cache::record_cooldown(crate::utils::now_unix());
            close(app);
            let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
            local::add_warning(
                &mut app.view.transcript,
                &id,
                &format!(
                    "Sign-in did not complete ({message}). Continuing with your existing API key."
                ),
            );
        }
        SignInEvent::OidcTenantSelectionRequired {
            attempt_id,
            tenants,
            current,
            suggested,
        } => tenant::enter_select_tenant(app, attempt_id, tenants, current, suggested),
        SignInEvent::OidcTenantSelectionFailed { message } => {
            tenant::apply_selection_failed(app, message);
        }
        SignInEvent::OidcCompleted { .. } | SignInEvent::Completed { .. } => {}
    }
}

fn completed_message(
    removal: Option<StoredApiKeyRemoval>,
    shell_api_key_preserved: bool,
) -> &'static str {
    match (removal, shell_api_key_preserved) {
        (None, true) => {
            "Switched to Mistral account sign-in (OIDC). Your shell MISTRAL_API_KEY was left untouched for other tools."
        }
        (Some(StoredApiKeyRemoval::Removed), true) => {
            "Switched to Mistral account sign-in (OIDC). Removed your local stored API key; your shell MISTRAL_API_KEY was left untouched for other tools."
        }
        (Some(StoredApiKeyRemoval::Skipped), true) => {
            "Switched to Mistral account sign-in (OIDC). Your local API key was kept; your shell MISTRAL_API_KEY was left untouched for other tools."
        }
        (None, false) => "Switched to Mistral account sign-in (OIDC).",
        (Some(StoredApiKeyRemoval::Removed), false) => {
            "Switched to Mistral account sign-in (OIDC). Removed your local stored API key."
        }
        (Some(StoredApiKeyRemoval::Skipped), false) => {
            "Switched to Mistral account sign-in (OIDC). Your local API key was kept."
        }
        (Some(StoredApiKeyRemoval::AccountMismatch), true) => {
            "Switched to Mistral account sign-in (OIDC). Your API key belongs to a different workspace or account and was kept; your shell MISTRAL_API_KEY was left untouched for other tools."
        }
        (Some(StoredApiKeyRemoval::AccountMismatch), false) => {
            "Switched to Mistral account sign-in (OIDC). Your local API key belongs to a different workspace or account and was kept."
        }
        (Some(StoredApiKeyRemoval::Unverified), true) => {
            "Switched to Mistral account sign-in (OIDC). Could not verify account ownership, so your API key was kept; your shell MISTRAL_API_KEY was left untouched for other tools."
        }
        (Some(StoredApiKeyRemoval::Unverified), false) => {
            "Switched to Mistral account sign-in (OIDC). Could not verify account ownership, so your local API key was kept."
        }
        (Some(StoredApiKeyRemoval::Failed), _) => {
            "Switched to Mistral account sign-in (OIDC). Could not remove your local stored API key; it was kept."
        }
    }
}

fn record_outcome(
    app: &App,
    outcome: &str,
    removal: Option<StoredApiKeyRemoval>,
    error_type: Option<&str>,
    error_reason: Option<&str>,
) {
    let mut props = json!({
        "outcome": outcome,
        "api_key_removal": removal.map_or("skipped", StoredApiKeyRemoval::as_wire),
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
        telemetry::event::OIDC_MIGRATION_OUTCOME,
        telemetry::bmap(props),
    );
}

pub(super) fn copy_active_link(app: &mut App) {
    let target = match &app.oidc_migration.phase {
        Phase::SigningIn(view) => view
            .verification_uri_complete
            .as_deref()
            .or(view.sign_in_url.as_deref())
            .or(view.verification_uri.as_deref())
            .map(str::to_owned),
        Phase::Prompt | Phase::SelectTenant(_) => None,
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
    let url = match &app.oidc_migration.phase {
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
