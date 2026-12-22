//! OIDC organization & workspace listing, selection RPCs, and pure matching helpers.

use serde::Deserialize;
use serde_json::json;
use tokio::time::{timeout_at, Instant};

use super::oidc::{start_params, start_with_options, OidcStart, SETUP_OIDC_START};
use super::oidc_sink::{EventSink, OidcFailure, PollCompletion};
use super::rpc::{call, into_setup_error, is_unknown_param, SetupError};
use super::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use crate::server::{CliAuthMechanism, Client};

pub const SETUP_OIDC_LIST_TENANTS: &str = "setup/oidc-list-tenants";
pub const SETUP_OIDC_SELECT_TENANT: &str = "setup/oidc-select-tenant";

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OidcTenantOption {
    pub organization_id: String,
    pub organization_name: String,
    pub workspace_id: String,
    pub workspace_name: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OidcTenantRef {
    #[serde(default)]
    pub organization_id: Option<String>,
    #[serde(default)]
    pub workspace_id: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OidcListTenants {
    pub tenants: Vec<OidcTenantOption>,
    #[serde(default)]
    pub current: Option<OidcTenantRef>,
    #[serde(default)]
    pub suggested: Option<OidcTenantRef>,
    #[serde(default)]
    pub env_override: Option<OidcTenantRef>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OidcSelectTenant {
    pub organization_id: String,
    pub workspace_id: String,
    #[serde(default)]
    pub cli_auth_mechanism: Option<String>,
    #[serde(default)]
    pub stored_api_key_removal: Option<String>,
    #[serde(default)]
    pub shell_api_key_preserved: Option<bool>,
}

/// Match a server-suggested tenant (from API-key identity) against the user's OIDC tenants:
/// exact org+workspace match first, else exact workspace, else unique workspace in matching org.
pub fn match_suggested_tenant<'a>(
    tenants: &'a [OidcTenantOption],
    suggested: Option<&OidcTenantRef>,
) -> Option<&'a OidcTenantOption> {
    let suggested = suggested?;
    if let (Some(org_id), Some(ws_id)) = (
        suggested.organization_id.as_deref(),
        suggested.workspace_id.as_deref(),
    ) {
        if let Some(exact) = tenants
            .iter()
            .find(|t| t.organization_id == org_id && t.workspace_id == ws_id)
        {
            return Some(exact);
        }
    } else if let Some(ws_id) = suggested.workspace_id.as_deref() {
        if let Some(exact) = tenants.iter().find(|t| t.workspace_id == ws_id) {
            return Some(exact);
        }
    }
    if let Some(org_id) = suggested.organization_id.as_deref() {
        let mut in_org = tenants.iter().filter(|t| t.organization_id == org_id);
        if let (Some(only), None) = (in_org.next(), in_org.next()) {
            return Some(only);
        }
    }
    None
}

/// Organization display name, adding a short 8-char UUID suffix only when two distinct orgs share a name.
pub fn display_org_name(tenant: &OidcTenantOption, all: &[OidcTenantOption]) -> String {
    let duplicate_name = all.iter().any(|other| {
        other.organization_id != tenant.organization_id
            && other.organization_name == tenant.organization_name
    });
    if duplicate_name {
        let suffix: String = tenant.organization_id.chars().take(8).collect();
        format!("{} ({suffix})", tenant.organization_name)
    } else {
        tenant.organization_name.clone()
    }
}

/// Group `tenants` by distinct `organization_id` in original order.
#[derive(Debug, Clone)]
pub(super) struct OrgGroup {
    pub id: String,
    pub display_name: String,
    pub workspace_indices: Vec<usize>,
}

pub(super) fn group_organizations(tenants: &[OidcTenantOption]) -> Vec<OrgGroup> {
    let mut groups: Vec<OrgGroup> = Vec::new();
    for (idx, tenant) in tenants.iter().enumerate() {
        if let Some(existing) = groups.iter_mut().find(|g| g.id == tenant.organization_id) {
            existing.workspace_indices.push(idx);
        } else {
            groups.push(OrgGroup {
                id: tenant.organization_id.clone(),
                display_name: display_org_name(tenant, tenants),
                workspace_indices: vec![idx],
            });
        }
    }
    groups
}

pub(super) fn fuzzy_sort<T>(items: Vec<T>, score: impl Fn(&T) -> Option<i64>) -> Vec<T> {
    let mut scored: Vec<(usize, i64, T)> = items
        .into_iter()
        .enumerate()
        .filter_map(|(pos, item)| score(&item).map(|s| (pos, s, item)))
        .collect();
    scored.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    scored.into_iter().map(|(_, _, item)| item).collect()
}

pub async fn list_tenants(client: &Client) -> Result<OidcListTenants, SetupError> {
    let value = call(client, SETUP_OIDC_LIST_TENANTS, json!({})).await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

pub async fn select_tenant(
    client: &Client,
    organization_id: &str,
    workspace_id: &str,
    attempt_id: Option<&str>,
) -> Result<OidcSelectTenant, SetupError> {
    let mut params = serde_json::Map::new();
    params.insert("organizationId".into(), json!(organization_id));
    params.insert("workspaceId".into(), json!(workspace_id));
    if let Some(attempt_id) = attempt_id {
        params.insert("attemptId".into(), json!(attempt_id));
    }
    let value = call(
        client,
        SETUP_OIDC_SELECT_TENANT,
        serde_json::Value::Object(params),
    )
    .await?;
    serde_json::from_value(value).map_err(|error| SetupError::Failed(error.to_string()))
}

/// Start OIDC sign-in with ADR 0014 version-skew fallback when an older app-server
/// rejects the additive `deferApiKeyCleanup` parameter.
pub(super) async fn start_for_run(
    client: &Client,
    deadline: Instant,
    remove_stored_api_key: bool,
    defer_api_key_cleanup: bool,
    trigger: Option<&str>,
) -> Result<(OidcStart, bool), OidcFailure> {
    let params = start_params(None, remove_stored_api_key, defer_api_key_cleanup, trigger);
    let first = timeout_at(deadline, client.request_err(SETUP_OIDC_START, params))
        .await
        .map_err(|_| OidcFailure::expired(false))?;
    match first {
        Ok(value) => serde_json::from_value(value)
            .map(|resp| (resp, defer_api_key_cleanup))
            .map_err(|e| OidcFailure::from_setup_error(SetupError::Failed(e.to_string()))),
        Err(ref err) if defer_api_key_cleanup && is_unknown_param(err, "deferApiKeyCleanup") => {
            let fallback = timeout_at(
                deadline,
                start_with_options(client, None, remove_stored_api_key, false, trigger),
            )
            .await
            .map_err(|_| OidcFailure::expired(false))?
            .map_err(OidcFailure::from_setup_error)?;
            Ok((fallback, false))
        }
        Err(err)
            if (err.code.as_str() == Some("invalid_params")
                || err.code.as_i64() == Some(-32602))
                && !err.message.is_empty() =>
        {
            Err(OidcFailure::from_setup_error(SetupError::Failed(
                err.message,
            )))
        }
        Err(err) => Err(OidcFailure::from_setup_error(into_setup_error(err))),
    }
}

/// Post-sign-in tenant resolution for deferred OIDC migration: auto-selects when a single
/// tenant or suggested match exists (or env override is active), else asks the UI to pick.
pub(super) async fn finalize_migration_tenants(
    client: &Client,
    attempt_id: &str,
    fallback: PollCompletion,
    tx: &EventSink,
) -> Result<(), OidcFailure> {
    let (org_id, ws_id, retry_list) = match list_tenants(client).await {
        Ok(list) => {
            if list.env_override.is_some() || list.tenants.is_empty() {
                (String::new(), String::new(), None)
            } else if let Some(m) = match_suggested_tenant(&list.tenants, list.suggested.as_ref()) {
                let (org, ws) = (m.organization_id.clone(), m.workspace_id.clone());
                (org, ws, Some(list))
            } else if list.tenants.len() == 1 {
                let only = &list.tenants[0];
                let (org, ws) = (only.organization_id.clone(), only.workspace_id.clone());
                (org, ws, Some(list))
            } else {
                return tx
                    .send(SignInEvent::OidcTenantSelectionRequired {
                        attempt_id: attempt_id.to_owned(),
                        tenants: list.tenants,
                        current: list.current,
                        suggested: list.suggested,
                        storage_notice: fallback.storage_notice,
                    })
                    .await;
            }
        }
        Err(SetupError::Unavailable) => return tx.send_completed(fallback).await,
        Err(_) => (String::new(), String::new(), None),
    };
    match select_tenant(client, &org_id, &ws_id, Some(attempt_id)).await {
        Ok(res) => {
            tx.send_completed(PollCompletion {
                cli_auth_mechanism: res
                    .cli_auth_mechanism
                    .as_deref()
                    .and_then(CliAuthMechanism::from_wire)
                    .or(fallback.cli_auth_mechanism),
                stored_api_key_removal: res
                    .stored_api_key_removal
                    .as_deref()
                    .and_then(StoredApiKeyRemoval::from_wire),
                shell_api_key_preserved: res
                    .shell_api_key_preserved
                    .unwrap_or(fallback.shell_api_key_preserved),
                storage_notice: fallback.storage_notice,
            })
            .await
        }
        Err(SetupError::Unavailable) => tx.send_completed(fallback).await,
        Err(SetupError::Failed(message)) => {
            if let Some(list) = retry_list {
                tx.send(SignInEvent::OidcTenantSelectionRequired {
                    attempt_id: attempt_id.to_owned(),
                    tenants: list.tenants,
                    current: list.current,
                    suggested: list.suggested,
                    storage_notice: fallback.storage_notice,
                })
                .await?;
                return tx
                    .send(SignInEvent::OidcTenantSelectionFailed { message })
                    .await;
            }
            // Poll already bound OIDC on the server; keep client synced instead of reporting failure.
            tx.send_completed(PollCompletion {
                stored_api_key_removal: Some(StoredApiKeyRemoval::Failed),
                ..fallback
            })
            .await
        }
    }
}
