//! The `/whoami` slash command and account summary formatter.

use std::sync::Arc;

use serde_json::Value;

use super::event::{dispatch, CommandEvent};
use super::provider_auth::{self, literal};
use super::simple::add_text;
use crate::app::App;
use crate::post_ready::{self, AccountReads};
use crate::server::Client;

pub(super) fn run(app: &mut App, client: &Arc<Client>) {
    // The post-ready fetch already read identity and account, so only a model
    // switch (a different credential) re-reads them; the credential source is
    // always read fresh, like `/status`.
    let model = crate::usage_gauge::account_model(app).to_owned();
    let cached = app.whoami.hit(&model).cloned();
    let Some((session_id, tx)) = dispatch(app) else {
        if let Some(reads) = &cached {
            add_text(app, &whoami_text(reads, None));
        }
        return;
    };
    if cached.is_none() {
        app.begin_command_loading(crate::ui::loading::COMMAND_LOADING_STATUS);
        app.whoami.ask(model.clone());
    }
    let client = client.clone();
    crate::work::spawn(async move {
        let auth = provider_auth::read(&client, &session_id);
        let (reads, auth) = match cached {
            Some(reads) => (Some(reads), auth.await),
            None => tokio::join!(
                post_ready::read_identity_account(&client, &session_id),
                auth
            ),
        };
        let _ = tx.try_send(CommandEvent::Whoami { model, reads, auth });
    });
}

fn non_empty_str<'a>(value: &'a Value, pointer: &str) -> Option<&'a str> {
    value
        .pointer(pointer)
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
}

// Display name: full name, else first name, else the email. The wire carries
// `firstName`/`lastName` only: the server's `IdentityView.name` is not serialized.
fn identity_name(identity: &Value, email: Option<&str>) -> Option<String> {
    let part = |key: &str| {
        identity
            .get(key)
            .and_then(Value::as_str)
            .filter(|v| !v.is_empty())
    };
    match (part("firstName"), part("lastName")) {
        (Some(first), Some(last)) => Some(format!("{first} {last}")),
        (Some(first), None) => Some(first.to_owned()),
        _ => email.map(str::to_owned),
    }
}

fn is_api_key_source(kind: &str) -> bool {
    matches!(kind, "process_env" | "vibe_home_env_file" | "os_keyring")
}

fn is_api_key_account(account: &Value) -> bool {
    account.get("apiKey").is_some_and(Value::is_object)
        || matches!(
            non_empty_str(account, "/plan/kind"),
            Some("api" | "mistral_code")
        )
}

// Trust unverified `/v1/users/me` tenant names only with positive API-key
// evidence: an in-use API-key source from `providerAuth/read`, or (when the
// auth read failed/is absent) an API-key `/whoami` payload on `account`.
// An `unavailable` OIDC source or a failed auth + account read stays closed.
fn trusts_identity_tenant(account: &Value, auth: Option<&Value>) -> bool {
    match auth {
        Some(view) => provider_auth::active_credential_source(view)
            .is_some_and(|source| is_api_key_source(&source.kind)),
        None => is_api_key_account(account),
    }
}

// Prefer account-context tenant names; fall back to `/v1/users/me` only when
// `account` confirms the same tenant ID (older backend omitting names) or when
// `trust_identity_tenant` proves an API-key credential. Never show a
// mismatched browser-session tenant alongside an OIDC session or failed reads.
fn tenant_name<'a>(
    account: &'a Value,
    identity: &'a Value,
    account_name_key: &str,
    account_id_key: &str,
    identity_key: &str,
    trust_identity_tenant: bool,
) -> Option<&'a str> {
    if let Some(name) = account
        .get(account_name_key)
        .and_then(Value::as_str)
        .filter(|name| !name.is_empty())
    {
        return Some(name);
    }
    let account_id = account
        .get(account_id_key)
        .and_then(Value::as_str)
        .filter(|id| !id.is_empty());
    let identity_id = non_empty_str(identity, &format!("/{identity_key}/id"));
    match account_id {
        Some(id) if identity_id == Some(id) => {
            non_empty_str(identity, &format!("/{identity_key}/name"))
        }
        Some(_) => None,
        None if trust_identity_tenant => non_empty_str(identity, &format!("/{identity_key}/name")),
        None => None,
    }
}

/// The `/whoami` body, or a fallback without an identity, then the credential source and the switch offer.
pub fn whoami_text(reads: &AccountReads, auth: Option<&Value>) -> String {
    let mut lines = vec!["## Who am I".to_owned(), String::new()];
    let auth = auth.or(reads.auth.as_ref());
    let trust_identity_tenant = trusts_identity_tenant(&reads.account, auth);
    let source = auth.and_then(provider_auth::active_source_line);
    let offer = crate::startup::banners::plan_offer(&reads.account, auth)
        .and_then(|o| o.switch_key.then_some(o.text));
    if reads.identity.is_null() {
        lines.push("No Mistral account information is available.".to_owned());
        if let Some(source) = source {
            lines.extend([String::new(), source]);
        }
        lines.extend(offer.into_iter().flat_map(|text| [String::new(), text]));
        return lines.join("\n");
    }
    let identity = &reads.identity;
    let email = identity
        .get("email")
        .and_then(Value::as_str)
        .filter(|email| !email.is_empty());
    let name = identity_name(identity, email);
    if let Some(name) = name.filter(|name| Some(name.as_str()) != email) {
        lines.push(format!("- **Name**: {name}"));
    }
    if let Some(email) = email {
        lines.push(format!("- **Email**: {email}"));
    }
    for (label, account_name_key, account_id_key, identity_key) in [
        ("Workspace", "workspaceName", "workspaceId", "workspace"),
        (
            "Organization",
            "organizationName",
            "organizationId",
            "organization",
        ),
    ] {
        if let Some(name) = tenant_name(
            &reads.account,
            identity,
            account_name_key,
            account_id_key,
            identity_key,
            trust_identity_tenant,
        ) {
            lines.push(format!("- **{label}**: {name}"));
        }
    }
    if let Some(plan) = post_ready::plan_title(&reads.account) {
        lines.push(format!("- **Plan**: {plan}"));
    }
    for (label, key) in [
        ("API key", "preview"),
        ("Key scope", "scope"),
        ("Access scope", "accessScope"),
    ] {
        if let Some(value) = reads
            .account
            .pointer(&format!("/apiKey/{key}"))
            .and_then(Value::as_str)
        {
            lines.push(format!("- **{label}**: {}", literal(value)));
        }
    }
    lines.extend(source);
    lines.extend(offer.into_iter().flat_map(|text| [String::new(), text]));
    lines.join("\n")
}
