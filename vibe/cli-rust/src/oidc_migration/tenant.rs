//! Async tenant selection submission for the OIDC soft-migration bottom app.

use std::sync::Arc;

use crate::app::App;
use crate::server::{CliAuthMechanism, Client};
use crate::setup::auth::oidc;
use crate::setup::auth::oidc_tenants::{OidcTenantOption, OidcTenantRef};
use crate::setup::auth::rpc::SetupError;
use crate::setup::auth::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use crate::setup::auth::tenant_picker::TenantPicker;

use super::{close, Event, Phase, SelectTenantView};

pub(super) fn enter_select_tenant(
    app: &mut App,
    attempt_id: String,
    tenants: Vec<OidcTenantOption>,
    current: Option<OidcTenantRef>,
    suggested: Option<OidcTenantRef>,
) {
    app.oidc_migration.cancel = None;
    app.oidc_migration.phase = Phase::SelectTenant(SelectTenantView {
        attempt_id,
        picker: TenantPicker::new(tenants, suggested.as_ref(), current.as_ref()),
        submitting: false,
    });
}

pub(super) fn apply_selection_failed(app: &mut App, message: String) {
    if let Phase::SelectTenant(view) = &mut app.oidc_migration.phase {
        view.submitting = false;
        view.picker.error = Some(message);
    }
}

/// Persist the selected organization/workspace and finalize deferred migration cleanup.
pub(super) fn submit_tenant(
    app: &mut App,
    client: &Arc<Client>,
    organization_id: String,
    workspace_id: String,
) {
    let attempt_id = match &mut app.oidc_migration.phase {
        Phase::SelectTenant(view) if !view.submitting => {
            view.submitting = true;
            view.picker.error = None;
            view.attempt_id.clone()
        }
        _ => return,
    };
    spawn_select_tenant(app, client, attempt_id, organization_id, workspace_id);
}

/// Skip explicit tenant selection (Esc) and finalize migration cleanup with the default tenant.
pub(super) fn skip_tenant_selection(app: &mut App, client: &Arc<Client>) {
    submit_tenant(app, client, String::new(), String::new());
}

/// Reconcile deferred server cleanup when `OidcTenantSelectionRequired` arrives after close.
pub(super) fn reconcile_closed_selection(app: &mut App, client: &Arc<Client>, attempt_id: String) {
    spawn_select_tenant(app, client, attempt_id, String::new(), String::new());
}

fn spawn_select_tenant(
    app: &mut App,
    client: &Arc<Client>,
    attempt_id: String,
    org_id: String,
    ws_id: String,
) {
    let Some(tx) = app.events.clone() else {
        close(app);
        return;
    };
    let generation = app.oidc_migration.generation;
    let client = client.clone();
    crate::work::spawn(async move {
        let event = match oidc::select_tenant(&client, &org_id, &ws_id, Some(&attempt_id)).await {
            Ok(res) => SignInEvent::OidcCompleted {
                cli_auth_mechanism: res
                    .cli_auth_mechanism
                    .as_deref()
                    .and_then(CliAuthMechanism::from_wire)
                    .or(Some(CliAuthMechanism::Oidc)),
                stored_api_key_removal: res
                    .stored_api_key_removal
                    .as_deref()
                    .and_then(StoredApiKeyRemoval::from_wire),
                shell_api_key_preserved: res.shell_api_key_preserved.unwrap_or(false),
            },
            Err(SetupError::Unavailable) => SignInEvent::OidcTenantSelectionFailed {
                message: "This app-server does not support organization selection.".into(),
            },
            Err(SetupError::Failed(message)) => SignInEvent::OidcTenantSelectionFailed { message },
        };
        let _ = tx
            .send(crate::ui_event::UiEvent::OidcMigration(Event {
                generation,
                event,
            }))
            .await;
    });
}
