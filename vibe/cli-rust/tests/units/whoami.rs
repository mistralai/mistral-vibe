//! The `/whoami` body renderer.

use serde_json::json;

use vibe_rs::commands::whoami::whoami_text;
use vibe_rs::post_ready::AccountReads;

fn reads(account: serde_json::Value) -> AccountReads {
    AccountReads {
        identity: json!({"id": "user-1", "email": "ada@example.com"}),
        account,
        auth: None,
    }
}

#[test]
fn renders_api_key_preview_and_scopes() {
    let text = whoami_text(
        &reads(json!({
            "status": "ready",
            "apiKey": {"preview": "****wxyz", "scope": "workspace", "accessScope": "shared_only"},
        })),
        None,
    );
    assert_eq!(
        text,
        "## Who am I\n\n\
         - **Email**: ada@example.com\n\
         - **API key**: \\*\\*\\*\\*wxyz\n\
         - **Key scope**: workspace\n\
         - **Access scope**: shared\\_only"
    );
}

#[test]
fn omits_access_scope_when_backend_does_not_send_it() {
    let text = whoami_text(
        &reads(json!({
            "status": "ready",
            "apiKey": {"preview": "****wxyz", "scope": "vibe", "accessScope": null},
        })),
        None,
    );
    assert!(text.ends_with("- **Key scope**: vibe"), "{text}");
}

#[test]
fn omits_api_key_lines_without_api_key() {
    let text = whoami_text(&reads(json!({"status": "unavailable"})), None);
    assert_eq!(text, "## Who am I\n\n- **Email**: ada@example.com");
}

fn auth(sources: serde_json::Value) -> serde_json::Value {
    json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "envFilePath": "/nonexistent-home/.vibe/.env",
        "sources": sources,
    })
}

#[test]
fn appends_the_credential_source_in_use() {
    let view = auth(json!([
        {"kind": "process_env", "state": "in_use"},
        {"kind": "os_keyring", "state": "available"},
    ]));
    let text = whoami_text(&reads(json!({"status": "unavailable"})), Some(&view));
    assert_eq!(
        text,
        "## Who am I\n\n\
         - **Email**: ada@example.com\n\
         - **Credential source (MISTRAL\\_API\\_KEY)**: Process environment"
    );
}

#[test]
fn names_the_source_without_an_identity() {
    let view = auth(json!([{"kind": "os_keyring", "state": "in_use"}]));
    let text = whoami_text(&AccountReads::default(), Some(&view));
    assert_eq!(
        text,
        "## Who am I\n\n\
         No Mistral account information is available.\n\n\
         - **Credential source (MISTRAL\\_API\\_KEY)**: OS keyring"
    );
}

#[test]
fn names_the_cli_oidc_session_as_the_source() {
    let view = auth(json!([{"kind": "cli_oidc", "state": "in_use"}]));
    let text = whoami_text(&reads(json!({"status": "unavailable"})), Some(&view));
    assert!(
        text.ends_with("- **Credential source (MISTRAL\\_API\\_KEY)**: CLI OIDC session"),
        "{text}"
    );
}

#[test]
fn omits_the_source_line_when_none_is_in_use() {
    let view = auth(json!([{"kind": "os_keyring", "state": "available"}]));
    let text = whoami_text(&AccountReads::default(), Some(&view));
    assert!(!text.contains("Credential source"), "{text}");
    let adc = json!({"authKind": "google_adc"});
    assert!(!whoami_text(&AccountReads::default(), Some(&adc)).contains("Credential source"));
}

#[test]
fn ends_with_the_plan_offer_after_the_credential_source() {
    let view = auth(json!([{"kind": "os_keyring", "state": "in_use"}]));
    let text = whoami_text(
        &reads(json!({
            "status": "ready",
            "plan": {"kind": "api", "name": "FREE", "title": "Free"},
            "planOffer": {"kind": "switch_api_key", "url": "https://example.test/key"},
            "apiKey": {"preview": "****wxyz", "scope": "workspace", "accessScope": null},
        })),
        Some(&view),
    );
    assert!(
        text.ends_with(
            "- **Key scope**: workspace\n\
             - **Credential source (MISTRAL\\_API\\_KEY)**: OS keyring\n\n\
             You have Vibe Pro, but this API key (saved `MISTRAL_API_KEY` from OS keyring) does not use it.\n\n\
             To use your plan, quit and run `vibe --setup`, then choose the recommended \
             sign-in option. Or copy your [Vibe Pro API key](https://example.test/key), \
             choose **Use an API key** and paste it."
        ),
        "{text}"
    );
}

#[test]
fn warns_about_shell_override_in_whoami_plan_offer() {
    let view = auth(json!([
        {"kind": "process_env", "state": "in_use"},
        {"kind": "os_keyring", "state": "available"},
    ]));
    let text = whoami_text(
        &reads(json!({
            "status": "ready",
            "plan": {"kind": "api", "name": "FREE", "title": "Free"},
            "planOffer": {"kind": "switch_api_key", "url": "https://example.test/key"},
        })),
        Some(&view),
    );
    assert!(
        text.contains("`MISTRAL_API_KEY` from your shell environment"),
        "{text}"
    );
    assert!(
        text.contains(
            "`MISTRAL_API_KEY` in your shell environment overrides any saved sign-in or key"
        ),
        "{text}"
    );

    let cached = AccountReads {
        identity: json!({"id": "user-1", "email": "ada@example.com"}),
        account: json!({
            "status": "ready",
            "plan": {"kind": "api", "name": "FREE", "title": "Free"},
            "planOffer": {"kind": "switch_api_key", "url": "https://example.test/key"},
        }),
        auth: Some(view),
    };
    let fallback = whoami_text(&cached, None);
    assert!(
        fallback.contains("- **Credential source (MISTRAL\\_API\\_KEY)**: Process environment"),
        "{fallback}"
    );
    assert!(
        fallback.contains(
            "`MISTRAL_API_KEY` in your shell environment overrides any saved sign-in or key"
        ),
        "{fallback}"
    );
}

#[test]
fn a_key_setup_holds_gets_no_shell_advice_in_the_plan_offer() {
    let view = auth(json!([
        {"kind": "process_env", "state": "in_use", "heldBySetup": true},
        {"kind": "os_keyring", "state": "unavailable"},
    ]));
    let text = whoami_text(
        &reads(json!({
            "status": "ready",
            "plan": {"kind": "api", "name": "FREE", "title": "Free"},
            "planOffer": {"kind": "switch_api_key", "url": "https://example.test/key"},
        })),
        Some(&view),
    );
    assert!(
        text.contains(
            "You have Vibe Pro, but this API key (`MISTRAL_API_KEY` kept in memory by setup) \
             does not use it.\n\nTo use your plan, quit and run `vibe --setup`"
        ),
        "{text}"
    );
    assert!(!text.contains("shell"), "{text}");
}

#[test]
fn omits_the_plan_offer_without_a_switch_offer() {
    let text = whoami_text(&reads(json!({"status": "ready", "planOffer": null})), None);
    assert!(!text.contains("Vibe Pro"), "{text}");
    let upgrade = json!({"status": "ready", "planOffer": {"kind": "upgrade_to_pro", "url": "u"}});
    let text = whoami_text(&reads(upgrade), None);
    assert!(!text.contains("Vibe Pro"), "{text}");
}

#[test]
fn shows_the_switch_offer_without_an_identity() {
    let reads = AccountReads {
        identity: serde_json::Value::Null,
        account: json!({"planOffer": {"kind": "switch_api_key", "url": "u"}}),
        auth: None,
    };
    let text = whoami_text(&reads, None);
    assert!(text.starts_with("## Who am I\n\nNo Mistral account information is available."));
    assert!(
        text.ends_with("choose **Use an API key** and paste it."),
        "{text}"
    );
}

#[test]
fn prefers_account_tenant_names_over_mismatched_identity_names() {
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        }),
        account: json!({
            "status": "ready",
            "plan": {"kind": "chat", "name": "FREE", "title": "Free"},
            "organizationId": "org-personal",
            "organizationName": "Personal",
            "workspaceId": "ws-personal",
            "workspaceName": "Personal Default",
        }),
        auth: None,
    };
    let text = whoami_text(&reads, None);
    assert!(text.contains("- **Workspace**: Personal Default"), "{text}");
    assert!(text.contains("- **Organization**: Personal"), "{text}");
    assert!(!text.contains("Domain Logic"), "{text}");
}

#[test]
fn falls_back_to_identity_tenant_names_when_account_omits_them() {
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-1", "name": "Acme"},
            "workspace": {"id": "ws-1", "name": "Default"},
        }),
        account: json!({
            "status": "ready",
            "plan": {"kind": "api", "name": "PAY_AS_YOU_GO", "title": "Pay-as-you-go"},
        }),
        auth: None,
    };
    let text = whoami_text(&reads, None);
    assert!(text.contains("- **Workspace**: Default"), "{text}");
    assert!(text.contains("- **Organization**: Acme"), "{text}");
}

#[test]
fn omits_mismatched_identity_tenant_names_when_account_has_ids_without_names() {
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        }),
        account: json!({
            "status": "ready",
            "plan": {"kind": "chat", "name": "FREE", "title": "Free"},
            "organizationId": "org-personal",
            "workspaceId": "ws-personal",
        }),
        auth: None,
    };
    let text = whoami_text(&reads, None);
    assert!(!text.contains("Domain Logic"), "{text}");
    assert!(!text.contains("- **Workspace**:"), "{text}");
    assert!(!text.contains("- **Organization**:"), "{text}");
    assert!(text.contains("- **Plan**: Free"), "{text}");
}

#[test]
fn falls_back_to_identity_tenant_names_when_account_ids_match_without_names() {
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-1", "name": "Acme"},
            "workspace": {"id": "ws-1", "name": "Default"},
        }),
        account: json!({
            "status": "ready",
            "plan": {"kind": "chat", "name": "TEAM", "title": "Team"},
            "organizationId": "org-1",
            "workspaceId": "ws-1",
        }),
        auth: None,
    };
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
fn omits_mismatched_identity_tenant_names_for_oidc_when_account_context_fails() {
    let view = auth(json!([{"kind": "cli_oidc", "state": "in_use"}]));
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        }),
        account: json!({"status": "unavailable"}),
        auth: None,
    };
    let text = whoami_text(&reads, Some(&view));
    assert!(text.contains("- **Email**: ada@example.com"), "{text}");
    assert!(text.contains("CLI OIDC session"), "{text}");
    assert!(!text.contains("Domain Logic"), "{text}");
    assert!(!text.contains("- **Workspace**:"), "{text}");
    assert!(!text.contains("- **Organization**:"), "{text}");
}

#[test]
fn falls_back_to_identity_tenant_names_for_api_key_when_account_is_unavailable() {
    let view = auth(json!([{"kind": "process_env", "state": "in_use"}]));
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-1", "name": "Acme"},
            "workspace": {"id": "ws-1", "name": "Default"},
        }),
        account: json!({"status": "unavailable"}),
        auth: None,
    };
    let text = whoami_text(&reads, Some(&view));
    assert!(text.contains("- **Workspace**: Default"), "{text}");
    assert!(text.contains("- **Organization**: Acme"), "{text}");
}

#[test]
fn omits_identity_tenant_names_when_oidc_source_is_unavailable() {
    for kind in ["cli_oidc", "desktop_oidc"] {
        let view = auth(json!([{"kind": kind, "state": "unavailable"}]));
        let reads = AccountReads {
            identity: json!({
                "id": "user-1",
                "email": "ada@example.com",
                "organization": {"id": "org-browser", "name": "Domain Logic"},
                "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
            }),
            account: json!({"status": "unavailable"}),
            auth: None,
        };
        let text = whoami_text(&reads, Some(&view));
        assert!(text.contains("- **Email**: ada@example.com"), "{text}");
        assert!(!text.contains("Domain Logic"), "{text}");
        assert!(!text.contains("- **Workspace**:"), "{text}");
        assert!(!text.contains("- **Organization**:"), "{text}");
    }
}

#[test]
fn omits_identity_tenant_names_when_auth_and_account_are_unavailable() {
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-browser", "name": "Domain Logic"},
            "workspace": {"id": "ws-browser", "name": "Domain Logic WS"},
        }),
        account: json!({"status": "unavailable"}),
        auth: None,
    };
    let text = whoami_text(&reads, None);
    assert!(text.contains("- **Email**: ada@example.com"), "{text}");
    assert!(!text.contains("Domain Logic"), "{text}");
    assert!(!text.contains("- **Workspace**:"), "{text}");
    assert!(!text.contains("- **Organization**:"), "{text}");
}

#[test]
fn falls_back_to_identity_tenant_names_when_auth_read_fails_for_vibe_api_key() {
    let reads = AccountReads {
        identity: json!({
            "id": "user-1",
            "email": "ada@example.com",
            "organization": {"id": "org-1", "name": "Acme"},
            "workspace": {"id": "ws-1", "name": "Default"},
        }),
        account: json!({
            "status": "ready",
            "plan": {"kind": "chat", "name": "INDIVIDUAL", "title": "Pro"},
            "apiKey": {"preview": "****wxyz", "scope": "vibe"},
        }),
        auth: None,
    };
    let text = whoami_text(&reads, None);
    assert!(text.contains("- **Workspace**: Default"), "{text}");
    assert!(text.contains("- **Organization**: Acme"), "{text}");
}
