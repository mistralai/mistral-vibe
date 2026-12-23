//! Rollout mode parsing, failure classification, telemetry helpers, and status copy for OIDC migration.

use std::sync::Arc;

use serde_json::{json, Value};

use crate::app::{App, Severity};
use crate::server::Client;
use crate::setup::auth::oidc::CANCEL_TIMEOUT_REASON;
use crate::setup::auth::sign_in_flow::{SignInStatus, StoredApiKeyRemoval};
use crate::telemetry;
use crate::transcript::local;

use super::{cache, close, Phase, DEFAULT_CHOICE};

pub(super) const COMPLETED_NOTICE_SECS: u64 = 4;

/// Server-owned rollout mode for the OIDC migration prompt.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum MigrationMode {
    #[default]
    Soft,
    Forced,
}

impl MigrationMode {
    pub const fn as_wire(self) -> &'static str {
        match self {
            Self::Soft => "soft",
            Self::Forced => "forced",
        }
    }

    pub const fn is_forced(self) -> bool {
        matches!(self, Self::Forced)
    }
}

/// Whether `account/read` flagged this CLI user as eligible for OIDC migration.
pub fn server_offers_migration(account: &Value) -> bool {
    account.get("offerOidcMigration").and_then(Value::as_bool) == Some(true)
}

/// Server-reported migration mode, falling back to `Soft` for older servers that only send `offerOidcMigration`.
pub fn server_migration_mode(account: &Value) -> Option<MigrationMode> {
    if account.get("offerOidcMigration").and_then(Value::as_bool) == Some(false) {
        return None;
    }
    match account.get("oidcMigrationMode").and_then(Value::as_str) {
        Some("forced") => Some(MigrationMode::Forced),
        Some("soft") => Some(MigrationMode::Soft),
        _ => server_offers_migration(account).then_some(MigrationMode::Soft),
    }
}

/// Whether `account/read` describes an API (PAYG) plan rather than a Vibe chat plan.
pub fn account_is_payg(account: &Value) -> bool {
    account.pointer("/plan/kind").and_then(Value::as_str) == Some("api")
}

/// Consecutive non-user-fault failures in forced mode before letting the session continue on the API key.
pub const UNAVAILABLE_BYPASS_THRESHOLD: u8 = 2;

/// Consecutive account-mismatch rollbacks in forced mode before letting the session continue on the API key.
pub const MISMATCH_BYPASS_THRESHOLD: u8 = 2;

/// Whether a sign-in failure indicates OIDC outage/unavailability rather than user cancel, decline, or handoff timeout.
pub fn is_unavailable_failure(error_type: Option<&str>, error_reason: Option<&str>) -> bool {
    !matches!(error_type, Some("cancelled" | "access_denied"))
        && !matches!(
            error_reason,
            Some("cancelled" | "access_denied" | CANCEL_TIMEOUT_REASON)
        )
}

pub(super) fn record_action(app: &App, action: &str) {
    let props = json!({"action": action, "mode": app.oidc_migration.mode.as_wire()});
    telemetry::record(
        app,
        telemetry::event::OIDC_MIGRATION_PROMPT_ACTION,
        telemetry::bmap(props),
    );
}

pub(super) fn record_outcome(
    app: &App,
    outcome: &str,
    removal: Option<StoredApiKeyRemoval>,
    error_type: Option<&str>,
    error_reason: Option<&str>,
) {
    let mut props = json!({
        "outcome": outcome,
        "api_key_removal": removal.map_or("skipped", StoredApiKeyRemoval::as_wire),
        "mode": app.oidc_migration.mode.as_wire(),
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

/// Increment the forced-mode outage counter and report whether the bypass threshold was reached.
pub(super) fn advance_forced_unavailable(app: &mut App) -> bool {
    app.oidc_migration.consecutive_unavailable_failures = app
        .oidc_migration
        .consecutive_unavailable_failures
        .saturating_add(1);
    app.oidc_migration.consecutive_unavailable_failures >= UNAVAILABLE_BYPASS_THRESHOLD
}

/// Count one forced-mode outage failure and bypass for the current session once the threshold is reached.
pub(super) fn record_forced_unavailable_and_maybe_bypass(
    app: &mut App,
    error_type: Option<&str>,
    error_reason: Option<&str>,
    warning: &str,
) -> bool {
    if !advance_forced_unavailable(app) {
        return false;
    }
    app.oidc_migration.generation = app.oidc_migration.generation.wrapping_add(1);
    record_outcome(app, "bypassed_unavailable", None, error_type, error_reason);
    close(app);
    let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
    local::add_warning(&mut app.view.transcript, &id, warning);
    true
}

/// Close the migration prompt after an account-mismatch rollback, keeping the existing API key.
pub(super) fn finish_rolled_back(app: &mut App, client: &Arc<Client>, forced: bool) {
    if !forced {
        cache::record_cooldown(crate::utils::now_unix());
    }
    close(app);
    if forced {
        crate::post_ready::fetch(app, client);
    }
    let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
    let message = if forced {
        "Sign-in again resolved a different organization than your Vibe API key. Continuing this session with your existing API key; you will be prompted again next session to sign in with the Mistral account matching your API key."
    } else {
        "Sign-in resolved a different organization than your API key, so Vibe stayed on your existing API key."
    };
    local::add_warning(&mut app.view.transcript, &id, message);
    crate::ui::notice::show(
        app,
        Severity::Warning,
        "Kept your existing API key (different organization)",
        COMPLETED_NOTICE_SECS,
    );
}

/// Record transcript status, optional storage warning, and toast notice for a completed migration.
pub(super) fn finish_completed(
    app: &mut App,
    stored_api_key_removal: Option<StoredApiKeyRemoval>,
    shell_api_key_preserved: bool,
    storage_notice: Option<String>,
) {
    use StoredApiKeyRemoval as R;
    let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
    let message = completed_message(stored_api_key_removal, shell_api_key_preserved);
    let is_warning = matches!(
        stored_api_key_removal,
        Some(R::AccountMismatch | R::Unverified | R::Failed | R::Skipped)
    );
    let severity = if is_warning {
        local::add_warning(&mut app.view.transcript, &id, message);
        Severity::Warning
    } else {
        local::add_command_status(&mut app.view.transcript, &id, message);
        Severity::Information
    };
    if let Some(notice) = storage_notice {
        local::add_warning(&mut app.view.transcript, &format!("{id}-storage"), &notice);
    }
    crate::ui::notice::show(
        app,
        severity,
        "Switched to Mistral account sign-in (OIDC)",
        COMPLETED_NOTICE_SECS,
    );
}

pub(super) fn completed_message(
    removal: Option<StoredApiKeyRemoval>,
    shell_api_key_preserved: bool,
) -> &'static str {
    use StoredApiKeyRemoval as R;
    match (removal, shell_api_key_preserved) {
        (None, true) => "Switched to Mistral account sign-in (OIDC). Your shell MISTRAL_API_KEY was left untouched for other tools.",
        (Some(R::Removed), true) => "Switched to Mistral account sign-in (OIDC). Removed your local stored API key; your shell MISTRAL_API_KEY was left untouched for other tools.",
        (Some(R::Skipped), true) => "Switched to Mistral account sign-in (OIDC). Your local API key was kept; your shell MISTRAL_API_KEY was left untouched for other tools.",
        (None, false) => "Switched to Mistral account sign-in (OIDC).",
        (Some(R::Removed), false) => "Switched to Mistral account sign-in (OIDC). Removed your local stored API key.",
        (Some(R::Skipped), false) => "Switched to Mistral account sign-in (OIDC). Your local API key was kept.",
        (Some(R::AccountMismatch), true) => "Switched to Mistral account sign-in (OIDC). Your API key belongs to a different workspace or account and was kept; your shell MISTRAL_API_KEY was left untouched for other tools.",
        (Some(R::AccountMismatch), false) => "Switched to Mistral account sign-in (OIDC). Your local API key belongs to a different workspace or account and was kept.",
        (Some(R::Unverified), true) => "Switched to Mistral account sign-in (OIDC). Could not verify account ownership, so your API key was kept; your shell MISTRAL_API_KEY was left untouched for other tools.",
        (Some(R::Unverified), false) => "Switched to Mistral account sign-in (OIDC). Could not verify account ownership, so your local API key was kept.",
        (Some(R::Failed), _) => "Switched to Mistral account sign-in (OIDC). Could not remove your local stored API key; it was kept.",
    }
}

pub(super) fn return_to_prompt(app: &mut App, message: String, keep_cancel: bool) {
    if !keep_cancel {
        app.oidc_migration.cancel = None;
    }
    app.oidc_migration.phase = Phase::Prompt;
    app.oidc_migration.list.select(DEFAULT_CHOICE);
    app.oidc_migration.deferred_open = false;
    app.oidc_migration.opened_at = None;
    app.oidc_migration.retry_message = Some(message);
}

pub(super) fn apply_failed(
    app: &mut App,
    client: &Arc<Client>,
    message: String,
    error_type: Option<String>,
    error_reason: Option<String>,
) {
    let reason = error_reason.as_deref().or(error_type.as_deref());
    let forced = app.oidc_migration.mode.is_forced();
    if error_reason.as_deref() == Some(CANCEL_TIMEOUT_REASON) {
        let hint = if forced {
            "Press Enter to retry, or Ctrl+C to quit."
        } else {
            "Press Enter to retry, or Esc for later."
        };
        return_to_prompt(app, format!("{message} {hint}"), true);
        return;
    }
    if forced {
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
        let msg = format!(
            "Sign-in did not complete ({message}). Press Enter to retry, or Ctrl+C to quit."
        );
        return_to_prompt(app, msg, false);
        return;
    }
    record_outcome(app, "failed", None, error_type.as_deref(), reason);
    cache::record_cooldown(crate::utils::now_unix());
    close(app);
    let id = format!("rs-oidc-migration-{}", app.view.transcript.revision());
    let msg =
        format!("Sign-in did not complete ({message}). Continuing with your existing API key.");
    local::add_warning(&mut app.view.transcript, &id, &msg);
}

pub(super) fn status_label(status: &SignInStatus, is_device_flow: bool) -> &'static str {
    match status {
        SignInStatus::OpeningBrowser => "Opening your browser...",
        SignInStatus::Waiting if is_device_flow => "Waiting for authorization...",
        SignInStatus::Waiting => "Waiting for browser sign-in...",
        SignInStatus::Exchanging => "Completing sign-in...",
        SignInStatus::Completed => "Sign-in completed.",
    }
}
