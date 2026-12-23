//! Reconciling forced tenant-selection bypasses and bounded exit-time OIDC cancellations.

use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::{mpsc, oneshot};

use crate::app::{App, Severity};
use crate::commands::CommandEvent;
use crate::server::{CliAuthMechanism, Client, RequestFailure};
use crate::setup::auth::oidc::{self, CancelCompletion, OidcDone};
use crate::setup::auth::sign_in_flow::StoredApiKeyRemoval;
use crate::transcript::local;

use super::outcome::{completed_message, record_outcome, COMPLETED_NOTICE_SECS};
use super::{cancel_for_exit, Phase};

const BYPASS_RECONCILE_TIMEOUT: Duration = Duration::from_secs(5);
const EXIT_RECONCILE_TIMEOUT: Duration = Duration::from_secs(3);

type PostReadyTarget = (String, mpsc::Sender<CommandEvent>, String);

/// In-flight exit-time OIDC cancel waited on (bounded) during `EventLoop` teardown.
pub enum ExitCancel {
    Tenant(oneshot::Receiver<Result<Value, RequestFailure>>),
    SignIn(OidcDone),
}

/// Reconcile result emitted back to the main thread after forced tenant-selection bypass.
pub struct BypassReconciled {
    pub generation: u64,
    pub failure_message: String,
    pub outcome: Option<CancelCompletion>,
}

/// Apply reconciled telemetry and user-facing copy once forced tenant-selection bypass settles.
pub fn apply_bypass_reconciled(app: &mut App, reconciled: BypassReconciled) {
    if reconciled.generation != app.oidc_migration.generation || app.oidc_migration.open {
        return;
    }
    let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
    let (warning, notice, storage_notice) = match reconciled.outcome {
        Some(done) if done.cli_auth_mechanism == CliAuthMechanism::ApiKey => {
            let removal = done
                .stored_api_key_removal
                .or(Some(StoredApiKeyRemoval::AccountMismatch));
            record_outcome(app, "rolled_back", removal, None, None);
            (
                format!(
                    "Organization selection is currently unavailable ({}). Sign-in resolved a different organization than your Vibe API key and was rolled back to your existing API key for this session; you will be prompted again next session.",
                    reconciled.failure_message
                ),
                Some("Kept your existing API key (different organization)"),
                None,
            )
        }
        Some(done) => {
            record_outcome(app, "completed", done.stored_api_key_removal, None, None);
            let detail =
                completed_message(done.stored_api_key_removal, done.shell_api_key_preserved);
            (
                format!(
                    "Organization selection is currently unavailable ({}). Finished sign-in on your default organization. {detail}",
                    reconciled.failure_message
                ),
                Some("Switched to Mistral account sign-in (OIDC)"),
                done.storage_notice,
            )
        }
        None => {
            record_outcome(
                app,
                "bypassed_unavailable",
                None,
                Some("client_error"),
                Some("tenant_selection_failed"),
            );
            (
                format!(
                    "Organization selection is currently unavailable ({}), and sign-in status could not be confirmed. Continuing this session.",
                    reconciled.failure_message
                ),
                None,
                None,
            )
        }
    };
    local::add_warning(&mut app.view.transcript, &id, &warning);
    if let Some(storage_notice) = storage_notice {
        local::add_warning(
            &mut app.view.transcript,
            &format!("{id}-storage"),
            &storage_notice,
        );
    }
    if let Some(notice) = notice {
        crate::ui::notice::show(app, Severity::Warning, notice, COMPLETED_NOTICE_SECS);
    }
}

async fn send_post_ready(client: &Arc<Client>, target: Option<PostReadyTarget>) {
    if let Some((session_id, tx, model)) = target {
        let reads = crate::post_ready::read(client, &session_id).await;
        let _ = tx.try_send(CommandEvent::PostReady { model, reads });
    }
}

/// Finalize deferred migration cleanup/rollback on the server after forced tenant-selection bypass.
pub(super) fn reconcile_bypassed_selection(
    app: &mut App,
    client: &Arc<Client>,
    attempt_id: Option<String>,
    failure_message: String,
) {
    app.whoami.clear();
    let generation = app.oidc_migration.generation;
    let Some(attempt_id) = attempt_id else {
        apply_bypass_reconciled(
            app,
            BypassReconciled {
                generation,
                failure_message,
                outcome: None,
            },
        );
        crate::post_ready::fetch(app, client);
        return;
    };
    let events_tx = app.events.clone();
    if events_tx.is_none() {
        apply_bypass_reconciled(
            app,
            BypassReconciled {
                generation,
                failure_message: failure_message.clone(),
                outcome: None,
            },
        );
    }
    let post_ready = app
        .session
        .session_id
        .clone()
        .zip(app.command_tx.clone())
        .map(|(session_id, tx)| {
            let model = crate::usage_gauge::account_model(app).to_owned();
            app.whoami.ask(model.clone());
            (session_id, tx, model)
        });
    let reply = client
        .send_now(oidc::SETUP_OIDC_CANCEL, json!({"attemptId": attempt_id}))
        .ok();
    let client = client.clone();
    crate::work::spawn(async move {
        let done = match reply {
            Some(mut reply) => {
                match tokio::time::timeout(BYPASS_RECONCILE_TIMEOUT, &mut reply).await {
                    Ok(Ok(Ok(value))) => oidc::parse_cancel_completion(&value),
                    Err(_) => {
                        let late_client = client.clone();
                        let late_post_ready = post_ready.clone();
                        crate::work::spawn_daemon(async move {
                            if let Ok(Ok(value)) = reply.await {
                                if let Some(done) = oidc::parse_cancel_completion(&value) {
                                    late_client.set_cli_auth_mechanism(done.cli_auth_mechanism);
                                    send_post_ready(&late_client, late_post_ready).await;
                                }
                            }
                        });
                        None
                    }
                    Ok(_) => None,
                }
            }
            None => None,
        };
        if let Some(done) = &done {
            client.set_cli_auth_mechanism(done.cli_auth_mechanism);
        }
        if let Some(tx) = events_tx {
            let _ = tx
                .send(crate::ui_event::UiEvent::OidcMigrationReconciled(
                    BypassReconciled {
                        generation,
                        failure_message,
                        outcome: done,
                    },
                ))
                .await;
        }
        send_post_ready(&client, post_ready).await;
    });
}

/// Reconcile a deferred tenant-selection attempt via `setup/oidc-cancel` on process exit.
pub(super) fn abandon_for_exit(app: &mut App, client: &Arc<Client>) {
    let attempt_id = match &app.oidc_migration.phase {
        Phase::SelectTenant(view) if !view.attempt_id.is_empty() => Some(view.attempt_id.clone()),
        _ => None,
    };
    app.oidc_migration.cancel = None;
    app.oidc_migration.phase = Phase::Prompt;
    let reply = attempt_id.and_then(|id| {
        client
            .send_now(oidc::SETUP_OIDC_CANCEL, json!({"attemptId": id}))
            .ok()
    });
    if let Some(reply) = reply {
        app.oidc_migration.pending_exit_cancel = Some(ExitCancel::Tenant(reply));
    } else {
        record_outcome(app, "abandoned_tenant_selection", None, None, None);
    }
}

async fn recv_cancel(
    reply: oneshot::Receiver<Result<Value, RequestFailure>>,
    timeout: Duration,
) -> Option<CancelCompletion> {
    let value = tokio::time::timeout(timeout, reply)
        .await
        .ok()?
        .ok()?
        .ok()?;
    oidc::parse_cancel_completion(&value)
}

/// Wait (bounded) for any in-flight exit-time `setup/oidc-cancel` reconcile and emit truthful telemetry once.
pub async fn await_exit_cancel(app: &mut App, client: &Arc<Client>, timeout: Duration) {
    let Some(pending) = app.oidc_migration.pending_exit_cancel.take() else {
        return;
    };
    match pending {
        ExitCancel::Tenant(reply) => {
            let done = recv_cancel(reply, timeout).await;
            finish_exit_cancel(app, client, done);
        }
        ExitCancel::SignIn(done) => {
            let _ = tokio::time::timeout(timeout, done.wait()).await;
        }
    }
}

/// Reconcile any active OIDC migration on process exit, bounded by timeout or a second OS signal.
pub async fn await_exit(
    app: &mut App,
    client: &Arc<Client>,
    shutdown: &mut crate::server::signal::ShutdownSignal,
) {
    cancel_for_exit(app, client);
    let Some(pending) = app.oidc_migration.pending_exit_cancel.take() else {
        return;
    };
    match pending {
        ExitCancel::Tenant(reply) => {
            let done = tokio::select! {
                done = recv_cancel(reply, EXIT_RECONCILE_TIMEOUT) => done,
                _ = shutdown.wait() => None,
            };
            finish_exit_cancel(app, client, done);
        }
        ExitCancel::SignIn(done) => {
            tokio::select! {
                _ = tokio::time::timeout(EXIT_RECONCILE_TIMEOUT, done.wait()) => {}
                _ = shutdown.wait() => {}
            }
        }
    }
}

fn finish_exit_cancel(app: &mut App, client: &Arc<Client>, done: Option<CancelCompletion>) {
    if let Some(done) = &done {
        client.set_cli_auth_mechanism(done.cli_auth_mechanism);
    }
    record_outcome(
        app,
        "abandoned_tenant_selection",
        done.and_then(|item| item.stored_api_key_removal),
        None,
        None,
    );
}
