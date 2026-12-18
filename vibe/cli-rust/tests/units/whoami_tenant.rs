//! Tenant resolution and server-gated fallback tests for `/whoami`.

use serde_json::{json, Value};

use vibe_rs::commands::whoami::whoami_text;
use vibe_rs::post_ready::AccountReads;

fn browser_reads(account: Value) -> AccountReads {
    AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        }),
        account,
        auth: None,
    }
}

fn acme_reads(account: Value) -> AccountReads {
    AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-1", "name": "Acme"},
            "workspace": {"id": "ws-1", "name": "Default"},
        }),
        account,
        auth: None,
    }
}

fn null_tenant_reads(account: Value) -> AccountReads {
    AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": null,
            "workspace": null,
        }),
        account,
        auth: None,
    }
}

fn mistral_auth(sources: Value) -> Value {
    json!({
        "providerName": "mistral",
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "envFilePath": "/nonexistent-home/.vibe/.env",
        "sources": sources,
    })
}

fn third_party_auth(provider: Option<&str>, env_var: &str) -> Value {
    let mut view = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": env_var,
        "envFilePath": "/nonexistent-home/.vibe/.env",
        "sources": [{"kind": "process_env", "state": "in_use"}],
    });
    if let Some(name) = provider {
        view["providerName"] = json!(name);
    }
    view
}

#[test]
fn prefers_account_tenant_names_over_mismatched_identity_names() {
    let reads = browser_reads(json!({
        "status": "ready",
        "plan": {"kind": "chat", "name": "FREE", "title": "Free"},
        "organizationId": "org-personal",
        "organizationName": "Personal",
        "workspaceId": "ws-personal",
        "workspaceName": "Personal Default",
    }));
    let text = whoami_text(&reads, None);
    assert!(text.contains("- **Workspace**: Personal Default"), "{text}");
    assert!(text.contains("- **Organization**: Personal"), "{text}");
    assert!(!text.contains("Domain Logic"), "{text}");
}

#[test]
fn falls_back_to_identity_tenant_names_when_account_omits_them() {
    let reads = acme_reads(json!({
        "status": "ready",
        "plan": {"kind": "api", "name": "PAY_AS_YOU_GO", "title": "Pay-as-you-go"},
    }));
    let text = whoami_text(&reads, None);
    assert!(text.contains("- **Workspace**: Default"), "{text}");
    assert!(text.contains("- **Organization**: Acme"), "{text}");
}

#[test]
fn omits_mismatched_identity_tenant_names_when_account_has_ids_without_names() {
    let reads = browser_reads(json!({
        "status": "ready",
        "plan": {"kind": "chat", "name": "FREE", "title": "Free"},
        "organizationId": "org-personal",
        "workspaceId": "ws-personal",
    }));
    let text = whoami_text(&reads, None);
    assert!(!text.contains("Domain Logic"), "{text}");
    assert!(!text.contains("- **Workspace**:"), "{text}");
    assert!(!text.contains("- **Organization**:"), "{text}");
    assert!(text.contains("- **Plan**: Free"), "{text}");
}

#[test]
fn falls_back_to_identity_tenant_names_when_account_ids_match_without_names() {
    let reads = acme_reads(json!({
        "status": "ready",
        "plan": {"kind": "chat", "name": "TEAM", "title": "Team"},
        "organizationId": "org-1",
        "workspaceId": "ws-1",
    }));
    let text = whoami_text(&reads, None);
    assert!(text.contains("- **Workspace**: Default"), "{text}");
    assert!(text.contains("- **Organization**: Acme"), "{text}");
}

#[test]
fn omits_unverified_identity_tenant_name_when_identity_id_is_missing() {
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"name": "Domain Logic"},
        }),
        account: json!({
            "status": "ready",
            "plan": {"kind": "chat", "name": "FREE", "title": "Free"},
            "organizationId": "org-personal",
        }),
        auth: None,
    };
    let text = whoami_text(&reads, None);
    assert!(!text.contains("Domain Logic"), "{text}");
    assert!(!text.contains("- **Organization**:"), "{text}");
}

#[test]
fn omits_tenant_rows_when_oidc_identity_fails_closed_with_null_tenants() {
    let view = mistral_auth(json!([{"kind": "cli_oidc", "state": "in_use"}]));
    let text = whoami_text(
        &null_tenant_reads(json!({"status": "unavailable"})),
        Some(&view),
    );
    assert!(text.contains("- **Email**: ada@example.com"), "{text}");
    assert!(text.contains("CLI OIDC session"), "{text}");
    assert!(!text.contains("- **Workspace**:"), "{text}");
    assert!(!text.contains("- **Organization**:"), "{text}");
}

#[test]
fn renders_authoritative_oidc_identity_tenant_names_when_account_is_unavailable() {
    let view = mistral_auth(json!([{"kind": "cli_oidc", "state": "in_use"}]));
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-personal", "name": "Personal"},
            "workspace": {"id": "ws-personal", "name": "Personal Default"},
        }),
        account: json!({"status": "unavailable"}),
        auth: None,
    };
    let text = whoami_text(&reads, Some(&view));
    assert!(text.contains("- **Workspace**: Personal Default"), "{text}");
    assert!(text.contains("- **Organization**: Personal"), "{text}");
    assert!(text.contains("CLI OIDC session"), "{text}");
}

#[test]
fn falls_back_to_identity_tenant_names_for_api_key_when_account_is_unavailable() {
    let view = mistral_auth(json!([{"kind": "process_env", "state": "in_use"}]));
    let text = whoami_text(&acme_reads(json!({"status": "unavailable"})), Some(&view));
    assert!(text.contains("- **Workspace**: Default"), "{text}");
    assert!(text.contains("- **Organization**: Acme"), "{text}");
}

#[test]
fn preserves_server_gated_identity_tenant_for_third_party_model_when_account_fails() {
    let cases = [
        third_party_auth(Some("anthropic"), "ANTHROPIC_API_KEY"),
        third_party_auth(None, "OPENAI_API_KEY"),
    ];
    let reads = acme_reads(json!({"status": "unavailable"}));
    for view in cases {
        let text = whoami_text(&reads, Some(&view));
        assert!(text.contains("- **Email**: ada@example.com"), "{text}");
        assert!(text.contains("- **Workspace**: Default"), "{text}");
        assert!(text.contains("- **Organization**: Acme"), "{text}");
    }
}

#[test]
fn omits_tenant_rows_for_third_party_model_when_oidc_identity_fails_closed() {
    let view = third_party_auth(Some("anthropic"), "ANTHROPIC_API_KEY");
    let text = whoami_text(
        &null_tenant_reads(json!({"status": "unavailable"})),
        Some(&view),
    );
    assert!(text.contains("- **Email**: ada@example.com"), "{text}");
    assert!(!text.contains("- **Workspace**:"), "{text}");
    assert!(!text.contains("- **Organization**:"), "{text}");
}

#[test]
fn uses_account_tenant_names_for_third_party_model_when_oidc_account_succeeds() {
    let view = third_party_auth(Some("anthropic"), "ANTHROPIC_API_KEY");
    let reads = browser_reads(json!({
        "status": "unavailable",
        "plan": {"kind": "chat", "name": "FREE", "title": "Free"},
        "organizationId": "org-personal",
        "organizationName": "Personal",
        "workspaceId": "ws-personal",
        "workspaceName": "Personal Default",
    }));
    let text = whoami_text(&reads, Some(&view));
    assert!(text.contains("- **Workspace**: Personal Default"), "{text}");
    assert!(text.contains("- **Organization**: Personal"), "{text}");
    assert!(!text.contains("Domain Logic"), "{text}");
}
