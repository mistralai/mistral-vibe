//! OIDC lifecycle and RPC wire tests with an isolated fake app-server.

use std::sync::Arc;
use std::time::Duration;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::{json, Value};
use tokio::time::timeout;
use vibe_rs::server::{CliAuthMechanism, Client};
use vibe_rs::setup::auth::browser_sign_in::SignInHandle;
use vibe_rs::setup::auth::oidc;
use vibe_rs::setup::auth::rpc::OidcFlow;
use vibe_rs::setup::auth::sign_in_flow::{SignInEvent, SignInStatus, StoredApiKeyRemoval};
use vibe_rs::setup::wizard::{actions, screens, submit, Action, OnboardingState, Screen};

use crate::onboarding_common::{fake_server, sandbox};

#[test]
#[ignore]
fn server_waiting() {
    let polls = std::cell::Cell::new(0);
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => {
                json!({"attemptId": "attempt"})
            }
            "setup/oidc-poll" => {
                polls.set(polls.get() + 1);
                let url = (polls.get() > 2).then_some("https://auth.mistral.ai/authorize");
                json!({"status": "waiting", "authorizationUrl": url})
            }
            "setup/submit-choices" => json!({"outcome": "completed"}),
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_slow_start() {
    fake_server::serve_scripted(|method, _| {
        if method == "setup/oidc-start" {
            std::thread::sleep(Duration::from_secs(6));
            return Ok(json!({"attemptId": "late"}));
        }
        Ok(json!({}))
    });
}

#[test]
#[ignore]
fn server_completed() {
    let polls = std::cell::Cell::new(0);
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => {
                json!({"attemptId": "attempt"})
            }
            "setup/oidc-poll" => {
                polls.set(polls.get() + 1);
                if polls.get() == 1 {
                    json!({"status": "exchanging", "authorizationUrl": "https://auth.mistral.ai/authorize"})
                } else {
                    json!({
                        "status": "completed",
                        "authorizationUrl": "https://auth.mistral.ai/authorize",
                        "cliAuthMechanism": "oidc",
                    })
                }
            }
            _ => json!({}),
        })
    });
}

async fn waiting(handle: &mut SignInHandle) {
    timeout(Duration::from_secs(2), async {
        loop {
            if matches!(
                handle.recv().await,
                Some(SignInEvent::StatusChanged(SignInStatus::Waiting))
            ) {
                break;
            }
        }
    })
    .await
    .unwrap();
}

async fn cancelled(client: &Client) -> Vec<Value> {
    timeout(Duration::from_secs(8), async {
        loop {
            let requests = fake_server::requests(client).await;
            if requests
                .iter()
                .any(|request| request["method"] == oidc::SETUP_OIDC_CANCEL)
            {
                return requests;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap()
}

#[tokio::test]
async fn abort_cancels_the_server_attempt() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_waiting")).await;
    let mut handle = oidc::spawn(client.clone());
    waiting(&mut handle).await;
    handle.abort();
    let requests = cancelled(&client).await;
    assert_eq!(
        requests.last().unwrap()["params"],
        json!({"attemptId": "attempt"})
    );
}

#[tokio::test]
async fn dropping_the_handle_cancels_the_server_attempt() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_waiting")).await;
    let mut handle = oidc::spawn(client.clone());
    waiting(&mut handle).await;
    drop(handle);
    cancelled(&client).await;
}

#[tokio::test]
async fn cancelling_during_start_preserves_attempt_id_beyond_five_seconds() {
    let sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_slow_start")).await;
    let handle = oidc::spawn(client.clone());
    tokio::time::sleep(Duration::from_millis(50)).await;
    handle.abort();
    let requests = cancelled(&client).await;
    assert_eq!(
        requests.last().unwrap()["params"],
        json!({"attemptId": "late"})
    );
    assert!(sandbox.recorded_opens().is_empty());
}

#[tokio::test]
async fn completed_status_emits_credential_free_completion() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_completed")).await;
    let mut handle = oidc::spawn(client.clone());
    waiting(&mut handle).await;
    assert!(matches!(
        handle.recv().await,
        Some(SignInEvent::StatusChanged(SignInStatus::Exchanging))
    ));
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::StatusChanged(SignInStatus::Completed))
    ));
    assert!(matches!(
        timeout(Duration::from_secs(1), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            ..
        })
    ));
    drop(handle);
    let requests = fake_server::requests(&client).await;
    assert_eq!(
        requests,
        vec![
            json!({"method": "setup/oidc-start", "params": {}}),
            json!({"method": "setup/oidc-poll", "params": {"attemptId": "attempt"}}),
            json!({"method": "setup/oidc-poll", "params": {"attemptId": "attempt"}}),
        ]
    );
}

#[tokio::test]
async fn complete_oidc_submits_choices_without_changing_the_gateway() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_waiting")).await;
    let mut wizard = OnboardingState {
        open: true,
        theme_selected: true,
        screen: Screen::SignInTarget,
        ..Default::default()
    };
    wizard.context.oidc_enabled = true;
    wizard.context.provider.name = "internal-ai-gateway".into();
    wizard.context.provider.api_base = "https://gateway.invalid".into();
    wizard.context.provider.browser_auth_base_url = None;
    wizard.context.provider.browser_auth_api_base_url = None;
    wizard.context.console_base_url = "https://console.gateway.invalid".into();
    wizard.context.vibe_base_url = "https://chat.gateway.invalid".into();
    wizard.config = wizard.context.clone();
    let expected = serde_json::to_value(submit::choices(&wizard)).unwrap();
    assert!(matches!(
        screens::handle_key(
            &mut wizard,
            KeyEvent::new(KeyCode::Enter, KeyModifiers::NONE)
        ),
        Some(Action::StartBrowserSignIn)
    ));
    assert_eq!(wizard.context, wizard.config);
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::CompleteOidc(Some(CliAuthMechanism::Oidc), None),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed(..))));
    let requests = fake_server::requests(&client).await;
    assert_eq!(requests.len(), 2);
    assert_eq!(requests[0]["method"], oidc::SETUP_OIDC_LIST_TENANTS);
    assert_eq!(requests[1]["method"], "setup/submit-choices");
    assert_eq!(requests[1]["params"], expected);
    assert_eq!(wizard.context, wizard.config);
    assert!(!wizard.open);
}

#[tokio::test]
async fn transport_failure_stays_an_error_without_a_legacy_fallback() {
    let mut handle = oidc::spawn(Arc::new(Client::stub()));
    assert!(matches!(
        timeout(Duration::from_secs(1), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::Failed { .. })
    ));
    assert!(handle.recv().await.is_none());
}

#[tokio::test]
async fn discovery_is_silent_then_opens_once_and_waits_immediately() {
    let sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_waiting")).await;
    let mut handle = oidc::spawn(client.clone());
    assert!(timeout(Duration::from_millis(300), handle.recv())
        .await
        .is_err());
    assert!(sandbox.recorded_opens().is_empty());
    assert!(matches!(
        handle.recv().await,
        Some(SignInEvent::Started { .. })
    ));
    assert!(matches!(
        handle.recv().await,
        Some(SignInEvent::StatusChanged(SignInStatus::OpeningBrowser))
    ));
    assert!(matches!(
        handle.recv().await,
        Some(SignInEvent::StatusChanged(SignInStatus::Waiting))
    ));
    assert!(timeout(Duration::from_millis(600), handle.recv())
        .await
        .is_err());
    assert_eq!(sandbox.recorded_opens().len(), 1);
    handle.abort();
    cancelled(&client).await;
}

#[tokio::test]
async fn cancelling_during_discovery_never_opens_a_browser() {
    let sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_waiting")).await;
    let handle = oidc::spawn(client.clone());
    timeout(Duration::from_secs(2), async {
        while fake_server::params_of(&client, oidc::SETUP_OIDC_POLL)
            .await
            .is_empty()
        {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    drop(handle);
    let requests = cancelled(&client).await;
    assert_eq!(
        requests.last().unwrap()["params"],
        json!({"attemptId": "attempt"})
    );
    assert!(sandbox.recorded_opens().is_empty());
}

#[test]
#[ignore]
fn server_device_completed() {
    let polls = std::cell::Cell::new(0);
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => {
                json!({"attemptId": "device-attempt", "flow": "device"})
            }
            "setup/oidc-poll" => {
                polls.set(polls.get() + 1);
                if polls.get() == 1 {
                    json!({
                        "status": "waiting",
                        "authorizationUrl": null,
                        "verificationUri": "https://auth.mistral.ai/device",
                        "verificationUriComplete": "https://auth.mistral.ai/device?user_code=WDJB-MJHT",
                        "userCode": "WDJB-MJHT",
                        "expiresIn": 600,
                    })
                } else {
                    json!({
                        "status": "completed",
                        "authorizationUrl": null,
                        "verificationUri": "https://auth.mistral.ai/device",
                        "verificationUriComplete": "https://auth.mistral.ai/device?user_code=WDJB-MJHT",
                        "userCode": "WDJB-MJHT",
                        "expiresIn": 600,
                        "cliAuthMechanism": "oidc",
                    })
                }
            }
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_device_waiting() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => {
                json!({"attemptId": "device-cancel", "flow": "device"})
            }
            "setup/oidc-poll" => json!({
                "status": "waiting",
                "authorizationUrl": null,
                "verificationUri": "https://auth.mistral.ai/device",
                "userCode": "WDJB-MJHT",
                "expiresIn": 600,
            }),
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_device_early_failed() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => {
                json!({"attemptId": "device-early-fail", "flow": "device"})
            }
            "setup/oidc-poll" => json!({
                "status": "failed",
                "authorizationUrl": null,
                "detail": "OIDC issuer does not support the device authorization flow",
                "errorType": "oidc_error",
                "errorReason": "provider_error",
            }),
            _ => json!({}),
        })
    });
}

#[tokio::test]
async fn device_flow_completes_without_opening_browser() {
    let sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_device_completed")).await;
    let mut handle = oidc::spawn(client.clone());
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::DeviceFlowStarted)
    ));
    match timeout(Duration::from_secs(2), handle.recv())
        .await
        .unwrap()
    {
        Some(SignInEvent::DeviceCodeReady {
            verification_uri,
            verification_uri_complete,
            user_code,
            fallback_reason,
        }) => {
            assert_eq!(verification_uri, "https://auth.mistral.ai/device");
            assert_eq!(
                verification_uri_complete.as_deref(),
                Some("https://auth.mistral.ai/device?user_code=WDJB-MJHT")
            );
            assert_eq!(user_code, "WDJB-MJHT");
            assert_eq!(fallback_reason, None);
        }
        other => panic!("expected DeviceCodeReady, got {other:?}"),
    }
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::StatusChanged(SignInStatus::Waiting))
    ));
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::StatusChanged(SignInStatus::Completed))
    ));
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            ..
        })
    ));
    assert!(sandbox.recorded_opens().is_empty());
}

#[tokio::test]
async fn device_flow_early_failure_emits_device_flow_started_and_retry_keeps_chrome() {
    let sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_device_early_failed")).await;
    let mut handle = oidc::spawn(client.clone());
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::DeviceFlowStarted)
    ));
    match timeout(Duration::from_secs(2), handle.recv())
        .await
        .unwrap()
    {
        Some(SignInEvent::Failed {
            message,
            error_type,
            error_reason,
        }) => {
            assert_eq!(
                message,
                "OIDC issuer does not support the device authorization flow"
            );
            assert_eq!(error_type.as_deref(), Some("oidc_error"));
            assert_eq!(error_reason.as_deref(), Some("provider_error"));
        }
        other => panic!("expected Failed, got {other:?}"),
    }
    assert!(sandbox.recorded_opens().is_empty());

    // Pressing retry (`r`) on a failed device flow preserves device chrome while restarting.
    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    wizard.context.oidc_enabled = true;
    wizard.browser_sign_in.device_flow = true;
    wizard.browser_sign_in.variant = vibe_rs::setup::wizard::SignInVariant::Error;
    let mut sign_in_rx = None;
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut sign_in_rx,
        &client,
        Action::RetrySignIn,
    )
    .await;
    assert!(close.is_none());
    assert!(wizard.browser_sign_in.device_flow);
    assert!(wizard.browser_sign_in.device_code.is_none());
    assert!(wizard.browser_sign_in.running);
    if let Some(rx) = sign_in_rx {
        rx.abort();
    }
}

#[tokio::test]
async fn device_flow_abort_cancels_attempt_without_opening_browser() {
    let sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_device_waiting")).await;
    let mut handle = oidc::spawn(client.clone());
    waiting(&mut handle).await;
    handle.abort();
    let requests = cancelled(&client).await;
    assert_eq!(
        requests.last().unwrap()["params"],
        json!({"attemptId": "device-cancel"})
    );
    assert!(sandbox.recorded_opens().is_empty());
}

#[test]
#[ignore]
fn server_device_fallback_to_browser() {
    let polls = std::cell::Cell::new(0);
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => {
                json!({"attemptId": "device-fallback", "flow": "device"})
            }
            "setup/oidc-poll" => {
                polls.set(polls.get() + 1);
                if polls.get() == 1 {
                    json!({
                        "status": "waiting",
                        "authorizationUrl": "https://auth.mistral.ai/authorize",
                    })
                } else {
                    json!({
                        "status": "completed",
                        "authorizationUrl": "https://auth.mistral.ai/authorize",
                        "cliAuthMechanism": "oidc",
                    })
                }
            }
            _ => json!({}),
        })
    });
}

#[tokio::test]
async fn device_flow_auto_fallback_to_browser_emits_started_and_opens_url() {
    let sandbox = sandbox::sandbox();
    let (client, _child) =
        fake_server::spawn(&test_name!("server_device_fallback_to_browser")).await;
    let mut handle = oidc::spawn(client.clone());
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::DeviceFlowStarted)
    ));
    match timeout(Duration::from_secs(2), handle.recv())
        .await
        .unwrap()
    {
        Some(SignInEvent::Started { sign_in_url }) => {
            assert_eq!(sign_in_url, "https://auth.mistral.ai/authorize");
        }
        other => panic!("expected Started after fallback, got {other:?}"),
    }
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::StatusChanged(SignInStatus::OpeningBrowser))
    ));
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::StatusChanged(SignInStatus::Waiting))
    ));
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::StatusChanged(SignInStatus::Completed))
    ));
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            ..
        })
    ));
    assert_eq!(sandbox.recorded_opens().len(), 1);
}

#[test]
#[ignore]
fn server_poll_error_with_completed_cancel() {
    fake_server::serve_scripted(|method, _| match method {
        "setup/oidc-start" => Ok(json!({"attemptId": "race-err"})),
        "setup/oidc-poll" => Err(json!({"code": -32602, "message": "poll timeout"})),
        "setup/oidc-cancel" => Ok(json!({
            "cliAuthMechanism": "oidc",
            "storedApiKeyRemoval": "account_mismatch",
        })),
        _ => Ok(json!({})),
    });
}

#[tokio::test]
async fn poll_error_checks_cancel_for_late_completion_in_wizard_and_migration() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) =
        fake_server::spawn(&test_name!("server_poll_error_with_completed_cancel")).await;

    // Wizard path (`oidc::spawn`) emits OidcCompleted instead of Failed.
    let mut handle = oidc::spawn(client.clone());
    assert!(matches!(
        timeout(Duration::from_secs(2), handle.recv())
            .await
            .unwrap(),
        Some(SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
            stored_api_key_removal: Some(StoredApiKeyRemoval::AccountMismatch),
            shell_api_key_preserved: false,
            ..
        })
    ));

    // Migration path (`oidc::spawn_migration`) also emits OidcCompleted with removal info.
    let (ui_tx, mut ui_rx) = tokio::sync::mpsc::channel(16);
    let _cancel = oidc::spawn_migration(client.clone(), ui_tx, 9);
    match timeout(Duration::from_secs(2), ui_rx.recv()).await.unwrap() {
        Some(vibe_rs::ui_event::UiEvent::OidcMigration(event)) => {
            assert_eq!(event.generation, 9);
            assert!(matches!(
                event.event,
                SignInEvent::OidcCompleted {
                    cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                    stored_api_key_removal: Some(StoredApiKeyRemoval::AccountMismatch),
                    shell_api_key_preserved: false,
                    ..
                }
            ));
        }
        _ => panic!("expected OidcMigration OidcCompleted event"),
    }
}

#[tokio::test]
async fn start_with_flow_sends_explicit_override_and_omits_when_none() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_device_waiting")).await;
    oidc::start(&client).await.unwrap();
    oidc::start_with_flow(&client, Some("device"))
        .await
        .unwrap();
    oidc::start_with_flow(&client, Some("browser"))
        .await
        .unwrap();
    let requests = fake_server::requests(&client).await;
    assert_eq!(
        requests,
        vec![
            json!({"method": "setup/oidc-start", "params": {}}),
            json!({"method": "setup/oidc-start", "params": {"flow": "device"}}),
            json!({"method": "setup/oidc-start", "params": {"flow": "browser"}}),
        ]
    );
}

#[tokio::test]
async fn start_and_retry_sign_in_set_initial_device_flow_only_for_oidc_device_target() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_device_waiting")).await;

    // Default Mistral target with server-resolved device flow enters device chrome immediately.
    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    wizard.context.oidc_enabled = true;
    wizard.context.oidc_flow = Some(OidcFlow::Device);
    wizard.context.provider.browser_auth_base_url = None;
    wizard.context.provider.browser_auth_api_base_url = None;
    let mut sign_in_rx = None;
    assert!(actions::handle_onboarding_action(
        &mut wizard,
        &mut sign_in_rx,
        &client,
        Action::StartBrowserSignIn,
    )
    .await
    .is_none());
    assert!(wizard.browser_sign_in.device_flow);
    if let Some(rx) = sign_in_rx.take() {
        rx.abort();
    }

    // Switching to "Other" (custom domain) never enters device chrome on start or retry.
    wizard.sign_in_target_selected = 1;
    wizard.browser_sign_in.device_flow = true;
    for action in [Action::StartBrowserSignIn, Action::RetrySignIn] {
        assert!(
            actions::handle_onboarding_action(&mut wizard, &mut sign_in_rx, &client, action)
                .await
                .is_none()
        );
        assert!(!wizard.browser_sign_in.device_flow);
        if let Some(rx) = sign_in_rx.take() {
            rx.abort();
        }
    }

    // An admin-pinned console never runs OIDC, so device chrome stays off.
    wizard.sign_in_target_selected = 0;
    wizard.context.pinned_console_url = Some("https://console.acme.internal".into());
    wizard.browser_sign_in.device_flow = true;
    for action in [Action::StartBrowserSignIn, Action::RetrySignIn] {
        assert!(
            actions::handle_onboarding_action(&mut wizard, &mut sign_in_rx, &client, action)
                .await
                .is_none()
        );
        assert!(!wizard.browser_sign_in.device_flow);
        if let Some(rx) = sign_in_rx.take() {
            rx.abort();
        }
    }
}
