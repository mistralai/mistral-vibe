//! Post-OIDC-sign-in organization & workspace selection actions for the onboarding wizard.

use std::sync::Arc;

use crossterm::event::KeyEvent;

use crate::server::{CliAuthMechanism, Client};
use crate::setup::auth::oidc;
use crate::setup::auth::rpc::SetupError;
use crate::setup::auth::tenant_picker::{PickerOutcome, TenantPicker};
use crate::setup::exit::SavedCredential;

use super::actions::{submit_choices, Close};
use super::{Action, OnboardingState, Screen};

pub(super) fn handle_key(state: &mut OnboardingState, key: KeyEvent) -> Option<Action> {
    match state.tenant_picker.handle_key(key) {
        PickerOutcome::None => None,
        PickerOutcome::Selected {
            organization_id,
            workspace_id,
        } => Some(Action::SelectTenant {
            organization_id,
            workspace_id,
        }),
        PickerOutcome::Skipped => Some(Action::SkipTenantSelection),
    }
}

pub(super) async fn finish_oidc_completion(
    wizard: &mut OnboardingState,
    client: &Arc<Client>,
    cli_auth_mechanism: Option<CliAuthMechanism>,
) -> Option<Close> {
    let shell_key_override = wizard.context.shell_key_override.clone();
    let close = submit_choices(
        wizard,
        client,
        &mut Vec::new(),
        Some(SavedCredential::OidcSignIn),
        shell_key_override,
    )
    .await;
    if matches!(close, Some(Close::Completed(..))) {
        if let Some(mechanism) = cli_auth_mechanism {
            client.set_cli_auth_mechanism(mechanism);
        }
    }
    close
}

pub(super) async fn resolve_api_key_tenant(wizard: &mut OnboardingState, api_key: &str) {
    if wizard.context.console_base_url != super::context::DEFAULT_CONSOLE_BASE_URL
        && !super::context::matches_launch_snapshot(&wizard.context, &wizard.config)
    {
        let (provider, vibe) = crate::setup::auth::whoami::resolve_tenant_domains(
            &wizard.context.provider,
            &wizard.context.console_base_url,
            api_key,
            &wizard.context.vibe_base_url,
            wizard.context.enable_system_trust_store,
        )
        .await;
        wizard.context.provider = provider;
        wizard.context.vibe_base_url = vibe;
    }
}

pub(super) async fn complete_oidc(
    wizard: &mut OnboardingState,
    client: &Arc<Client>,
    cli_auth_mechanism: Option<CliAuthMechanism>,
    storage_notice: Option<String>,
) -> Option<Close> {
    wizard.oidc_storage_notice = storage_notice;
    match oidc::list_tenants(client).await {
        Ok(list) => {
            if list.env_override.is_some() || list.tenants.is_empty() {
                return finish_oidc_completion(wizard, client, cli_auth_mechanism).await;
            }
            if list.tenants.len() == 1 {
                let only = &list.tenants[0];
                if let Err(err) =
                    oidc::select_tenant(client, &only.organization_id, &only.workspace_id, None)
                        .await
                {
                    tracing::warn!(?err, "auto-selecting single OIDC tenant failed");
                }
                return finish_oidc_completion(wizard, client, cli_auth_mechanism).await;
            }
            wizard.tenant_picker =
                TenantPicker::new(list.tenants, list.suggested.as_ref(), list.current.as_ref());
            wizard.tenant_auth_mechanism = cli_auth_mechanism;
            wizard.screen = Screen::TenantSelection;
            None
        }
        Err(err) => {
            tracing::warn!(
                ?err,
                "setup/oidc-list-tenants failed; continuing with default tenant"
            );
            finish_oidc_completion(wizard, client, cli_auth_mechanism).await
        }
    }
}

pub(super) async fn select_tenant(
    wizard: &mut OnboardingState,
    client: &Arc<Client>,
    organization_id: &str,
    workspace_id: &str,
) -> Option<Close> {
    match oidc::select_tenant(client, organization_id, workspace_id, None).await {
        Ok(_) => {
            let mechanism = wizard.tenant_auth_mechanism;
            finish_oidc_completion(wizard, client, mechanism).await
        }
        Err(SetupError::Unavailable) => {
            wizard.tenant_picker.error =
                Some("This app-server does not support organization selection.".into());
            None
        }
        Err(SetupError::Failed(error)) => {
            tracing::warn!(%error, "setup/oidc-select-tenant failed");
            wizard.tenant_picker.error = Some(error);
            None
        }
    }
}
