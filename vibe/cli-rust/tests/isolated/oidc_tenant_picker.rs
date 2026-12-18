//! Isolated fake-server wire tests for OIDC tenant listing, selection, and migration races.

use std::time::Duration;

use serde_json::json;
use tokio::time::timeout;
use vibe_rs::server::CliAuthMechanism;
use vibe_rs::setup::auth::oidc;
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, StoredApiKeyRemoval};
use vibe_rs::setup::wizard::{actions, Action, OnboardingState, Screen};

use crate::onboarding_common::{fake_server, sandbox};

#[test]
#[ignore]
fn server_multi_tenant_onboarding() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-list-tenants" => json!({
                "tenants": [
                    {"organizationId": "org-1", "organizationName": "Acme", "workspaceId": "ws-1", "workspaceName": "Default"},
                    {"organizationId": "org-2", "organizationName": "Beta", "workspaceId": "ws-2", "workspaceName": "Prod"}
                ],
                "current": { "organizationId": "org-2", "workspaceId": "ws-2" }
            }),
            "setup/oidc-select-tenant" => json!({"organizationId": "org-2", "workspaceId": "ws-2"}),
            "setup/submit-choices" => json!({"outcome": "completed"}),
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_single_tenant_onboarding() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-list-tenants" => json!({
                "tenants": [
                    {"organizationId": "org-only", "organizationName": "Solo", "workspaceId": "ws-only", "workspaceName": "Main"}
                ]
            }),
            "setup/oidc-select-tenant" => {
                json!({"organizationId": "org-only", "workspaceId": "ws-only"})
            }
            "setup/submit-choices" => json!({"outcome": "completed"}),
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_migration_auto_match_and_picker() {
    let calls = std::cell::Cell::new(0);
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => {
                let n = calls.get() + 1;
                calls.set(n);
                json!({"attemptId": format!("mig-{n}")})
            }
            "setup/oidc-poll" => json!({"status": "completed", "cliAuthMechanism": "oidc"}),
            "setup/oidc-list-tenants" => {
                let tenants = json!([
                    {"organizationId": "org-1", "organizationName": "Acme", "workspaceId": "ws-1", "workspaceName": "Default"},
                    {"organizationId": "org-2", "organizationName": "Beta", "workspaceId": "ws-2", "workspaceName": "Prod"}
                ]);
                if calls.get() == 1 {
                    json!({"tenants": tenants, "suggested": {"organizationId": "org-2", "workspaceId": "ws-2"}})
                } else {
                    json!({"tenants": tenants})
                }
            }
            "setup/oidc-select-tenant" => json!({
                "organizationId": "org-2",
                "workspaceId": "ws-2",
                "cliAuthMechanism": "oidc",
                "storedApiKeyRemoval": "removed",
                "shellApiKeyPreserved": false
            }),
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_legacy_rejects_defer_cleanup() {
    fake_server::serve_scripted(|method, msg| match method {
        "setup/oidc-start" => {
            if msg["params"].get("deferApiKeyCleanup").is_some() {
                Err(json!({
                    "code": "invalid_params",
                    "message": "Invalid request parameters",
                    "data": {
                        "errorCount": 1,
                        "issues": [
                            {
                                "path": ["deferApiKeyCleanup"],
                                "message": "Extra inputs are not permitted"
                            }
                        ]
                    }
                }))
            } else {
                Ok(json!({"attemptId": "legacy-1"}))
            }
        }
        "setup/oidc-poll" => Ok(json!({
            "status": "completed",
            "cliAuthMechanism": "oidc",
            "storedApiKeyRemoval": "removed"
        })),
        _ => Ok(json!({})),
    });
}

#[test]
#[ignore]
fn server_slow_list_tenants_and_cancel() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => json!({"attemptId": "mig-cancel"}),
            "setup/oidc-poll" => json!({"status": "completed", "cliAuthMechanism": "oidc"}),
            "setup/oidc-list-tenants" => {
                std::thread::sleep(Duration::from_millis(600));
                json!({"tenants": []})
            }
            "setup/oidc-cancel" => json!({
                "cliAuthMechanism": "oidc",
                "storedApiKeyRemoval": "removed",
                "shellApiKeyPreserved": false
            }),
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_auto_select_tenant_fails() {
    fake_server::serve_scripted(|method, _| match method {
        "setup/oidc-start" => Ok(json!({"attemptId": "mig-fail"})),
        "setup/oidc-poll" => Ok(json!({"status": "completed", "cliAuthMechanism": "oidc"})),
        "setup/oidc-list-tenants" => Ok(json!({
            "tenants": [
                {"organizationId": "org-1", "organizationName": "Acme", "workspaceId": "ws-1", "workspaceName": "Default"},
                {"organizationId": "org-2", "organizationName": "Beta", "workspaceId": "ws-2", "workspaceName": "Prod"}
            ],
            "suggested": {"organizationId": "org-2", "workspaceId": "ws-2"}
        })),
        "setup/oidc-select-tenant" => Err(json!({
            "code": "invalid_params",
            "message": "keyring locked"
        })),
        _ => Ok(json!({})),
    });
}

#[tokio::test]
async fn onboarding_oidc_multi_tenant_shows_picker_and_single_tenant_auto_selects() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_multi_tenant_onboarding")).await;
    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    assert!(actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::CompleteOidc(Some(CliAuthMechanism::Oidc), None),
    )
    .await
    .is_none());
    assert_eq!(wizard.screen, Screen::TenantSelection);
    assert_eq!(wizard.tenant_picker.org_list.selected(), 1);

    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::SelectTenant {
            organization_id: "org-2".into(),
            workspace_id: "ws-2".into(),
        },
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed(..))));
    let requests = fake_server::requests(&client).await;
    assert_eq!(
        requests
            .iter()
            .map(|r| r["method"].as_str().unwrap())
            .collect::<Vec<_>>(),
        vec![
            oidc::SETUP_OIDC_LIST_TENANTS,
            oidc::SETUP_OIDC_SELECT_TENANT,
            "setup/submit-choices",
        ]
    );
    assert_eq!(
        requests[1]["params"],
        json!({"organizationId": "org-2", "workspaceId": "ws-2"})
    );

    let (single_client, _single_child) =
        fake_server::spawn(&test_name!("server_single_tenant_onboarding")).await;
    let mut single_wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    let close = actions::handle_onboarding_action(
        &mut single_wizard,
        &mut None,
        &single_client,
        Action::CompleteOidc(Some(CliAuthMechanism::Oidc), None),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed(..))));
    let single_requests = fake_server::requests(&single_client).await;
    assert_eq!(
        single_requests
            .iter()
            .map(|r| r["method"].as_str().unwrap())
            .collect::<Vec<_>>(),
        vec![
            oidc::SETUP_OIDC_LIST_TENANTS,
            oidc::SETUP_OIDC_SELECT_TENANT,
            "setup/submit-choices",
        ]
    );
}

#[tokio::test]
async fn migration_defers_cleanup_and_auto_matches_suggested_or_prompts_picker() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) =
        fake_server::spawn(&test_name!("server_migration_auto_match_and_picker")).await;

    let (ui_tx, mut ui_rx) = tokio::sync::mpsc::channel(16);
    let _cancel1 = oidc::spawn_migration(client.clone(), ui_tx.clone(), 1);
    let mut saw_completed = false;
    timeout(Duration::from_secs(3), async {
        while let Some(vibe_rs::ui_event::UiEvent::OidcMigration(ev)) = ui_rx.recv().await {
            if let SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: Some(StoredApiKeyRemoval::Removed),
                shell_api_key_preserved: false,
                ..
            } = ev.event
            {
                saw_completed = true;
                break;
            }
        }
    })
    .await
    .unwrap();
    assert!(saw_completed);

    let _cancel2 = oidc::spawn_migration(client.clone(), ui_tx, 2);
    let mut saw_picker = false;
    timeout(Duration::from_secs(3), async {
        while let Some(vibe_rs::ui_event::UiEvent::OidcMigration(ev)) = ui_rx.recv().await {
            if let SignInEvent::OidcTenantSelectionRequired {
                attempt_id,
                tenants,
                ..
            } = ev.event
            {
                assert_eq!(attempt_id, "mig-2");
                assert_eq!(tenants.len(), 2);
                saw_picker = true;
                break;
            }
        }
    })
    .await
    .unwrap();
    assert!(saw_picker);

    let requests = fake_server::requests(&client).await;
    assert_eq!(
        requests[0],
        json!({
            "method": "setup/oidc-start",
            "params": {"removeStoredApiKey": true, "deferApiKeyCleanup": true}
        })
    );
    assert!(requests.iter().any(|r| {
        r["method"] == oidc::SETUP_OIDC_SELECT_TENANT
            && r["params"]
                == json!({"organizationId": "org-2", "workspaceId": "ws-2", "attemptId": "mig-1"})
    }));
}

#[tokio::test]
async fn migration_falls_back_when_older_server_rejects_defer_api_key_cleanup() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) =
        fake_server::spawn(&test_name!("server_legacy_rejects_defer_cleanup")).await;
    let (ui_tx, mut ui_rx) = tokio::sync::mpsc::channel(16);
    let _cancel = oidc::spawn_migration(client.clone(), ui_tx, 1);
    let mut completed = false;
    timeout(Duration::from_secs(3), async {
        while let Some(vibe_rs::ui_event::UiEvent::OidcMigration(ev)) = ui_rx.recv().await {
            if let SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: Some(StoredApiKeyRemoval::Removed),
                ..
            } = ev.event
            {
                completed = true;
                break;
            }
        }
    })
    .await
    .unwrap();
    assert!(completed);
    let requests = fake_server::requests(&client).await;
    let methods: Vec<&str> = requests
        .iter()
        .map(|r| r["method"].as_str().unwrap())
        .collect();
    assert_eq!(
        methods,
        vec!["setup/oidc-start", "setup/oidc-start", "setup/oidc-poll"]
    );
    assert_eq!(requests[1]["params"], json!({"removeStoredApiKey": true}));
}

#[tokio::test]
async fn migration_cancel_during_tenant_finalization_reconciles_via_oidc_cancel() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) =
        fake_server::spawn(&test_name!("server_slow_list_tenants_and_cancel")).await;
    let (ui_tx, mut ui_rx) = tokio::sync::mpsc::channel(16);
    let mut cancel = Some(oidc::spawn_migration(client.clone(), ui_tx, 1));
    let mut saw_completed = false;
    timeout(Duration::from_secs(4), async {
        while let Some(vibe_rs::ui_event::UiEvent::OidcMigration(ev)) = ui_rx.recv().await {
            match ev.event {
                SignInEvent::StatusChanged(
                    vibe_rs::setup::auth::sign_in_flow::SignInStatus::Completed,
                ) => {
                    // Cancel right as tenant listing starts.
                    drop(cancel.take());
                }
                SignInEvent::OidcCompleted {
                    cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                    stored_api_key_removal: Some(StoredApiKeyRemoval::Removed),
                    ..
                } => {
                    saw_completed = true;
                    break;
                }
                _ => {}
            }
        }
    })
    .await
    .unwrap();
    assert!(saw_completed);
    let requests = fake_server::requests(&client).await;
    assert!(requests.iter().any(|r| r["method"] == "setup/oidc-cancel"));
}

#[tokio::test]
async fn migration_auto_select_failure_opens_retryable_picker_instead_of_failed() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_auto_select_tenant_fails")).await;
    let (ui_tx, mut ui_rx) = tokio::sync::mpsc::channel(16);
    let _cancel = oidc::spawn_migration(client.clone(), ui_tx, 1);
    let mut saw_picker = false;
    let mut saw_error = false;
    timeout(Duration::from_secs(3), async {
        while let Some(vibe_rs::ui_event::UiEvent::OidcMigration(ev)) = ui_rx.recv().await {
            match ev.event {
                SignInEvent::OidcTenantSelectionRequired { attempt_id, .. } => {
                    assert_eq!(attempt_id, "mig-fail");
                    saw_picker = true;
                }
                SignInEvent::OidcTenantSelectionFailed { message } => {
                    assert!(message.contains("keyring locked"), "{message}");
                    saw_error = true;
                    break;
                }
                SignInEvent::Failed { message, .. } => {
                    panic!("must not emit Failed when OIDC is already bound: {message}");
                }
                _ => {}
            }
        }
    })
    .await
    .unwrap();
    assert!(saw_picker && saw_error);
}
