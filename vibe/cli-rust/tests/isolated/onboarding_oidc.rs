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
    let done = handle.cancel_and_take_done().unwrap();
    timeout(Duration::from_secs(1), done.wait()).await.unwrap();
    // Late start cleanup is tracked during the bounded grace window, then releases Work before 6s.
    assert!(!vibe_rs::work::idle());
    timeout(Duration::from_millis(5600), async {
        while !vibe_rs::work::idle() {
            vibe_rs::work::finished().await;
        }
    })
    .await
    .expect("stalled late start must release tracked Work after CLEANUP_TIMEOUT");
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
    wizard.context.provider.name = "example-gateway".into();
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
    oidc::start_with_flow(&client, Some(OidcFlow::Device))
        .await
        .unwrap();
    oidc::start_with_flow(&client, Some(OidcFlow::Browser))
        .await
        .unwrap();
    oidc::start_with_flow(&client, Some(OidcFlow::Unknown))
        .await
        .unwrap();
    let requests = fake_server::requests(&client).await;
    assert_eq!(
        requests,
        vec![
            json!({"method": "setup/oidc-start", "params": {}}),
            json!({"method": "setup/oidc-start", "params": {"flow": "device"}}),
            json!({"method": "setup/oidc-start", "params": {"flow": "browser"}}),
            json!({"method": "setup/oidc-start", "params": {}}),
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

#[test]
#[ignore]
fn server_switch_browser_to_device() {
    fake_server::serve_scripted(|method, msg| {
        let params = msg.get("params").unwrap_or(&Value::Null);
        Ok(match method {
            "setup/oidc-start" => {
                if params.get("flow").and_then(Value::as_str) == Some("device") {
                    json!({"attemptId": "device-2", "flow": "device"})
                } else {
                    json!({"attemptId": "browser-1"})
                }
            }
            "setup/oidc-poll" => match params.get("attemptId").and_then(Value::as_str) {
                Some("device-2") => json!({
                    "status": "completed",
                    "authorizationUrl": null,
                    "verificationUri": "https://auth.mistral.ai/device",
                    "userCode": "SWTC-7483",
                    "expiresIn": 600,
                    "cliAuthMechanism": "oidc",
                }),
                _ => json!({
                    "status": "waiting",
                    "authorizationUrl": "https://auth.mistral.ai/authorize?state=b1",
                }),
            },
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_switch_browser_already_completed_on_cancel() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => json!({"attemptId": "browser-race"}),
            "setup/oidc-poll" => json!({
                "status": "waiting",
                "authorizationUrl": "https://auth.mistral.ai/authorize?state=race",
            }),
            "setup/oidc-cancel" => json!({
                "cliAuthMechanism": "oidc",
                "storageNotice": "late browser completion preserved",
            }),
            _ => json!({}),
        })
    });
}

#[tokio::test]
async fn switch_to_device_cancels_browser_before_starting_device_flow() {
    let sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_switch_browser_to_device")).await;
    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    wizard.context.oidc_enabled = true;
    let mut sign_in_rx = None;
    actions::handle_onboarding_action(
        &mut wizard,
        &mut sign_in_rx,
        &client,
        Action::StartBrowserSignIn,
    )
    .await;
    waiting(sign_in_rx.as_mut().unwrap()).await;
    assert_eq!(sandbox.recorded_opens().len(), 1);

    actions::handle_onboarding_action(
        &mut wizard,
        &mut sign_in_rx,
        &client,
        Action::SwitchToDeviceFlow,
    )
    .await;
    assert!(wizard.browser_sign_in.device_flow);
    assert_eq!(wizard.oidc_flow_override, Some(OidcFlow::Device));
    let rx = sign_in_rx.as_mut().unwrap();
    let mut saw_device_code = false;
    let mut saw_completed = false;
    timeout(Duration::from_secs(3), async {
        while let Some(ev) = rx.recv().await {
            match ev {
                SignInEvent::DeviceCodeReady { user_code, .. } => {
                    assert_eq!(user_code, "SWTC-7483");
                    saw_device_code = true;
                }
                SignInEvent::OidcCompleted {
                    cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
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
    assert!(saw_device_code);
    assert!(saw_completed);
    // Switching to device flow never opens a second browser tab.
    assert_eq!(sandbox.recorded_opens().len(), 1);

    let requests = fake_server::requests(&client).await;
    let cancel_pos = requests
        .iter()
        .position(|r| {
            r["method"] == oidc::SETUP_OIDC_CANCEL && r["params"]["attemptId"] == "browser-1"
        })
        .expect("browser-1 cancelled");
    let device_start_pos = requests
        .iter()
        .position(|r| r["method"] == oidc::SETUP_OIDC_START && r["params"]["flow"] == "device")
        .expect("device flow started");
    assert!(
        cancel_pos < device_start_pos,
        "cancel must settle before device start: {requests:?}"
    );
}

#[tokio::test]
async fn switch_to_device_honors_late_browser_completion_without_starting_duplicate_attempt() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!(
        "server_switch_browser_already_completed_on_cancel"
    ))
    .await;
    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    wizard.context.oidc_enabled = true;
    let mut sign_in_rx = None;
    actions::handle_onboarding_action(
        &mut wizard,
        &mut sign_in_rx,
        &client,
        Action::StartBrowserSignIn,
    )
    .await;
    waiting(sign_in_rx.as_mut().unwrap()).await;

    actions::handle_onboarding_action(
        &mut wizard,
        &mut sign_in_rx,
        &client,
        Action::SwitchToDeviceFlow,
    )
    .await;
    let rx = sign_in_rx.as_mut().unwrap();
    match timeout(Duration::from_secs(2), rx.recv()).await.unwrap() {
        Some(SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
            storage_notice,
            ..
        }) => {
            assert_eq!(
                storage_notice.as_deref(),
                Some("late browser completion preserved")
            );
        }
        other => panic!("expected handed-off OidcCompleted, got {other:?}"),
    }
    let starts = fake_server::params_of(&client, oidc::SETUP_OIDC_START).await;
    assert_eq!(
        starts.len(),
        1,
        "must not start a second OIDC attempt after late browser completion: {starts:?}"
    );
}

#[tokio::test]
async fn migration_and_recovery_switch_to_device_preserve_server_params() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_switch_browser_to_device")).await;

    // Migration: preserves removeStoredApiKey + deferApiKeyCleanup alongside flow="device".
    let (mig_tx, mut mig_rx) = tokio::sync::mpsc::channel(16);
    let cancel1 = oidc::spawn_migration(client.clone(), mig_tx.clone(), 1);
    timeout(Duration::from_secs(2), async {
        while let Some(ev) = mig_rx.recv().await {
            if let vibe_rs::ui_event::UiEvent::OidcMigration(m) = ev {
                if matches!(m.event, SignInEvent::StatusChanged(SignInStatus::Waiting)) {
                    break;
                }
            }
        }
    })
    .await
    .unwrap();
    let prev = cancel1.cancel_and_take_done();
    let _cancel2 =
        oidc::spawn_migration_with_flow(client.clone(), mig_tx, 2, Some(OidcFlow::Device), prev);
    timeout(Duration::from_secs(2), async {
        while let Some(ev) = mig_rx.recv().await {
            if let vibe_rs::ui_event::UiEvent::OidcMigration(m) = ev {
                if m.generation == 2 && matches!(m.event, SignInEvent::DeviceCodeReady { .. }) {
                    break;
                }
            }
        }
    })
    .await
    .unwrap();
    assert!(
        !vibe_rs::oidc_migration::cache::is_suppressed(vibe_rs::utils::now_unix()),
        "switching to device flow must not record a 7-day migration cooldown"
    );

    // Recovery: preserves trigger="recovery" alongside flow="device".
    let (rec_tx, mut rec_rx) = tokio::sync::mpsc::channel(16);
    let rcancel1 = oidc::spawn_recovery(client.clone(), rec_tx.clone(), 1);
    timeout(Duration::from_secs(2), async {
        while let Some(ev) = rec_rx.recv().await {
            if let vibe_rs::ui_event::UiEvent::OidcRecovery(r) = ev {
                if matches!(r.event, SignInEvent::StatusChanged(SignInStatus::Waiting)) {
                    break;
                }
            }
        }
    })
    .await
    .unwrap();
    let rprev = rcancel1.cancel_and_take_done();
    let _rcancel2 =
        oidc::spawn_recovery_with_flow(client.clone(), rec_tx, 2, Some(OidcFlow::Device), rprev);
    timeout(Duration::from_secs(2), async {
        while let Some(ev) = rec_rx.recv().await {
            if let vibe_rs::ui_event::UiEvent::OidcRecovery(r) = ev {
                if r.generation == 2 && matches!(r.event, SignInEvent::OidcCompleted { .. }) {
                    break;
                }
            }
        }
    })
    .await
    .unwrap();

    let starts = fake_server::params_of(&client, oidc::SETUP_OIDC_START).await;
    assert!(
        starts.contains(&json!({
            "flow": "device",
            "removeStoredApiKey": true,
            "deferApiKeyCleanup": true,
        })),
        "migration device start missing params: {starts:?}"
    );
    assert!(
        starts.contains(&json!({
            "flow": "device",
            "trigger": "recovery",
        })),
        "recovery device start missing params: {starts:?}"
    );
}

#[test]
#[ignore]
fn server_switch_slow_cancel_completed() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => json!({"attemptId": "browser-slow-cancel"}),
            "setup/oidc-poll" => json!({
                "status": "waiting",
                "authorizationUrl": "https://auth.mistral.ai/authorize?state=slow",
            }),
            "setup/oidc-cancel" => {
                std::thread::sleep(Duration::from_millis(200));
                json!({
                    "cliAuthMechanism": "oidc",
                    "storedApiKeyRemoval": "removed",
                    "storageNotice": "preserved despite Esc during handoff",
                })
            }
            _ => json!({}),
        })
    });
}

#[tokio::test]
async fn esc_during_device_handoff_still_forwards_late_browser_completion() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) =
        fake_server::spawn(&test_name!("server_switch_slow_cancel_completed")).await;
    let (mig_tx, mut mig_rx) = tokio::sync::mpsc::channel(16);
    let cancel1 = oidc::spawn_migration(client.clone(), mig_tx.clone(), 1);
    timeout(Duration::from_secs(2), async {
        while let Some(ev) = mig_rx.recv().await {
            if let vibe_rs::ui_event::UiEvent::OidcMigration(m) = ev {
                if matches!(m.event, SignInEvent::StatusChanged(SignInStatus::Waiting)) {
                    break;
                }
            }
        }
    })
    .await
    .unwrap();

    // User presses d (gen 1 -> 2), then immediately presses Esc (drops cancel2) while cancel1 is settling.
    let prev = cancel1.cancel_and_take_done();
    let cancel2 =
        oidc::spawn_migration_with_flow(client.clone(), mig_tx, 2, Some(OidcFlow::Device), prev);
    drop(cancel2);

    // Late completion from cancel1 MUST still arrive on generation 2 with zero duplicate start.
    let mut saw_gen2_completed = false;
    timeout(Duration::from_secs(3), async {
        while let Some(ev) = mig_rx.recv().await {
            if let vibe_rs::ui_event::UiEvent::OidcMigration(m) = ev {
                if m.generation == 2 {
                    if let SignInEvent::OidcCompleted {
                        cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                        storage_notice,
                        ..
                    } = m.event
                    {
                        assert_eq!(
                            storage_notice.as_deref(),
                            Some("preserved despite Esc during handoff")
                        );
                        saw_gen2_completed = true;
                        break;
                    }
                }
            }
        }
    })
    .await
    .unwrap();
    assert!(saw_gen2_completed);
    let starts = fake_server::params_of(&client, oidc::SETUP_OIDC_START).await;
    assert_eq!(
        starts.len(),
        1,
        "Esc during handoff must never start a second OIDC attempt: {starts:?}"
    );
}

#[tokio::test]
async fn esc_after_empty_handoff_prevents_starting_device_flow() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_switch_browser_to_device")).await;
    let mut handle1 = oidc::spawn(client.clone());
    waiting(&mut handle1).await;

    // Let prev resolve empty before spawning and immediately cancelling so prev and cancel race.
    let prev = handle1.cancel_and_take_done();
    cancelled(&client).await;
    tokio::time::sleep(Duration::from_millis(50)).await;

    let handle2 = oidc::spawn_with_flow(client.clone(), Some(OidcFlow::Device), prev);
    let done2 = handle2.cancel_and_take_done().unwrap();
    timeout(Duration::from_secs(2), done2.wait()).await.unwrap();

    let starts = fake_server::params_of(&client, oidc::SETUP_OIDC_START).await;
    assert_eq!(
        starts.len(),
        1,
        "cancelled handoff must not start a second OIDC attempt: {starts:?}"
    );
}

#[test]
#[ignore]
fn server_stalled_start_then_device() {
    use std::io::BufRead;
    let mut requests: Vec<Value> = Vec::new();
    let mut stalled_start_id: Option<Value> = None;
    for line in std::io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.unwrap()).unwrap();
        let method = msg["method"].as_str().unwrap_or_default().to_owned();
        let Some(id) = msg.get("id").cloned() else {
            continue;
        };
        if method == "test/requests" {
            crate::common::self_exec::reply(&id, json!({"requests": requests}));
            continue;
        }
        let params = msg.get("params").cloned().unwrap_or(Value::Null);
        requests.push(json!({"method": method, "params": params}));
        match method.as_str() {
            "setup/oidc-start" if params.get("flow").and_then(Value::as_str) == Some("device") => {
                crate::common::self_exec::reply(
                    &id,
                    json!({"attemptId": "device-after-stall", "flow": "device"}),
                );
            }
            "setup/oidc-start" => {
                // Hold the initial browser start RPC open until after the device flow completes.
                stalled_start_id = Some(id);
            }
            "setup/oidc-poll" => {
                crate::common::self_exec::reply(
                    &id,
                    json!({
                        "status": "completed",
                        "authorizationUrl": null,
                        "verificationUri": "https://auth.mistral.ai/device",
                        "userCode": "STAL-7483",
                        "expiresIn": 600,
                        "cliAuthMechanism": "oidc",
                    }),
                );
                if let Some(late_id) = stalled_start_id.take() {
                    crate::common::self_exec::reply(
                        &late_id,
                        json!({"attemptId": "stalled-browser-1"}),
                    );
                }
            }
            _ => crate::common::self_exec::reply(&id, json!({})),
        }
    }
}

#[test]
#[ignore]
fn server_stalled_cancel() {
    use std::io::BufRead;
    let mut requests: Vec<Value> = Vec::new();
    for line in std::io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.unwrap()).unwrap();
        let method = msg["method"].as_str().unwrap_or_default().to_owned();
        let Some(id) = msg.get("id").cloned() else {
            continue;
        };
        if method == "test/requests" {
            crate::common::self_exec::reply(&id, json!({"requests": requests}));
            continue;
        }
        let params = msg.get("params").cloned().unwrap_or(Value::Null);
        requests.push(json!({"method": method, "params": params}));
        match method.as_str() {
            "setup/oidc-start" => {
                crate::common::self_exec::reply(&id, json!({"attemptId": "browser-hung-cancel"}));
            }
            "setup/oidc-poll" => {
                crate::common::self_exec::reply(
                    &id,
                    json!({
                        "status": "waiting",
                        "authorizationUrl": "https://auth.mistral.ai/authorize?state=hung",
                    }),
                );
            }
            // Deliberately never reply to setup/oidc-cancel to simulate a hung keyring cleanup.
            "setup/oidc-cancel" => {}
            _ => crate::common::self_exec::reply(&id, json!({})),
        }
    }
}

#[tokio::test]
async fn switch_to_device_does_not_block_on_stalled_previous_start_rpc() {
    let sandbox = sandbox::sandbox();
    let (client, _child) =
        fake_server::spawn(&test_name!("server_stalled_start_then_device")).await;
    let handle1 = oidc::spawn(client.clone());
    timeout(Duration::from_secs(2), async {
        while fake_server::params_of(&client, oidc::SETUP_OIDC_START)
            .await
            .is_empty()
        {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();

    // Cancel while setup/oidc-start #1 is still unanswered, then immediately start device flow.
    let prev = handle1.cancel_and_take_done();
    let mut handle2 = oidc::spawn_with_flow(client.clone(), Some(OidcFlow::Device), prev);
    let mut saw_device_code = false;
    let mut saw_completed = false;
    timeout(Duration::from_secs(2), async {
        while let Some(ev) = handle2.recv().await {
            match ev {
                SignInEvent::DeviceCodeReady { user_code, .. } => {
                    assert_eq!(user_code, "STAL-7483");
                    saw_device_code = true;
                }
                SignInEvent::OidcCompleted {
                    cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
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
    assert!(saw_device_code);
    assert!(saw_completed);

    // When the stalled browser start finally replies, background cleanup cancels it cleanly.
    let requests = cancelled(&client).await;
    assert!(
        requests.iter().any(|r| {
            r["method"] == oidc::SETUP_OIDC_CANCEL
                && r["params"]["attemptId"] == "stalled-browser-1"
        }),
        "late browser start must be cancelled cleanly: {requests:?}"
    );
    assert!(sandbox.recorded_opens().is_empty());
}

#[tokio::test]
async fn switch_to_device_surfaces_retryable_error_when_previous_cancel_stalls() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_stalled_cancel")).await;
    let mut handle1 = oidc::spawn(client.clone());
    waiting(&mut handle1).await;

    let prev = handle1.cancel_and_take_done();
    let mut handle2 = oidc::spawn_with_flow(client.clone(), Some(OidcFlow::Device), prev);
    match timeout(Duration::from_secs(8), handle2.recv())
        .await
        .expect("handoff must time out instead of hanging forever")
    {
        Some(SignInEvent::Failed {
            message,
            error_type,
            error_reason,
        }) => {
            assert!(
                message.to_lowercase().contains("cancel"),
                "expected clear cancel timeout error, got: {message}"
            );
            assert_eq!(error_type.as_deref(), Some("client_error"));
            assert_eq!(error_reason.as_deref(), Some("cancel_timeout"));
        }
        other => panic!("expected retryable Failed event on stalled cancel, got {other:?}"),
    }
    // Channel stays open while the slow cancel is still in flight so a late completion can land.
    assert!(
        timeout(Duration::from_millis(200), handle2.recv())
            .await
            .is_err(),
        "no spurious event while cancel is still stalled"
    );

    let starts = fake_server::params_of(&client, oidc::SETUP_OIDC_START).await;
    assert_eq!(
        starts.len(),
        1,
        "must not start an overlapping device flow while previous cancel is still hung: {starts:?}"
    );
}

#[test]
#[ignore]
fn server_slow_cancel_after_cleanup_timeout() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => json!({"attemptId": "browser-slow-after-timeout"}),
            "setup/oidc-poll" => json!({
                "status": "waiting",
                "authorizationUrl": "https://auth.mistral.ai/authorize?state=slow-timeout",
            }),
            "setup/oidc-cancel" => {
                std::thread::sleep(Duration::from_millis(5300));
                json!({
                    "cliAuthMechanism": "oidc",
                    "storedApiKeyRemoval": "removed",
                    "storageNotice": "late completion after cleanup timeout",
                })
            }
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn server_delayed_start_and_cancel() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "setup/oidc-start" => {
                std::thread::sleep(Duration::from_millis(250));
                json!({"attemptId": "delayed-start-1"})
            }
            "setup/oidc-cancel" => {
                std::thread::sleep(Duration::from_millis(250));
                json!({})
            }
            _ => json!({}),
        })
    });
}

#[tokio::test]
async fn slow_cancel_after_timeout_delivers_late_completion_to_all_replacement_flows() {
    let _sandbox = sandbox::sandbox();
    let (wiz_client, _wiz_child) =
        fake_server::spawn(&test_name!("server_slow_cancel_after_cleanup_timeout")).await;
    let (mig_client, _mig_child) =
        fake_server::spawn(&test_name!("server_slow_cancel_after_cleanup_timeout")).await;
    let (rec_client, _rec_child) =
        fake_server::spawn(&test_name!("server_slow_cancel_after_cleanup_timeout")).await;

    let wizard_fut = async {
        let mut handle1 = oidc::spawn(wiz_client.clone());
        waiting(&mut handle1).await;
        let prev = handle1.cancel_and_take_done();
        let mut handle2 = oidc::spawn_with_flow(wiz_client.clone(), Some(OidcFlow::Device), prev);
        match timeout(Duration::from_secs(8), handle2.recv())
            .await
            .unwrap()
        {
            Some(SignInEvent::Failed { error_reason, .. }) => {
                assert_eq!(error_reason.as_deref(), Some(oidc::CANCEL_TIMEOUT_REASON));
            }
            other => panic!("expected wizard cancel_timeout Failed, got {other:?}"),
        }
        match timeout(Duration::from_secs(4), handle2.recv())
            .await
            .expect("late completion must arrive on replacement wizard handle")
        {
            Some(SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                storage_notice,
                ..
            }) => {
                assert_eq!(
                    storage_notice.as_deref(),
                    Some("late completion after cleanup timeout")
                );
            }
            other => panic!("expected wizard late OidcCompleted, got {other:?}"),
        }
    };

    let migration_fut = async {
        let (mig_tx, mut mig_rx) = tokio::sync::mpsc::channel(16);
        let cancel1 = oidc::spawn_migration(mig_client.clone(), mig_tx.clone(), 1);
        timeout(Duration::from_secs(2), async {
            while let Some(ev) = mig_rx.recv().await {
                if let vibe_rs::ui_event::UiEvent::OidcMigration(m) = ev {
                    if matches!(m.event, SignInEvent::StatusChanged(SignInStatus::Waiting)) {
                        break;
                    }
                }
            }
        })
        .await
        .unwrap();
        let prev = cancel1.cancel_and_take_done();
        let cancel2 = oidc::spawn_migration_with_flow(
            mig_client.clone(),
            mig_tx,
            2,
            Some(OidcFlow::Device),
            prev,
        );
        let mut app = vibe_rs::app::App::default();
        let (tel_tx, mut tel_rx) = tokio::sync::mpsc::channel(16);
        app.telemetry_tx = Some(tel_tx);
        app.oidc_migration.open = true;
        app.oidc_migration.generation = 2;
        app.oidc_migration.cancel = Some(cancel2);
        app.oidc_migration.phase =
            vibe_rs::oidc_migration::Phase::SigningIn(vibe_rs::oidc_migration::SignInView {
                is_device_flow: true,
                status: "Starting device sign-in...".into(),
                ..Default::default()
            });

        let failed_ev = timeout(Duration::from_secs(8), async {
            while let Some(ev) = mig_rx.recv().await {
                if let vibe_rs::ui_event::UiEvent::OidcMigration(m) = ev {
                    if m.generation == 2 {
                        return m;
                    }
                }
            }
            panic!("migration channel closed before cancel_timeout");
        })
        .await
        .unwrap();
        assert!(matches!(
            &failed_ev.event,
            SignInEvent::Failed { error_reason, .. }
                if error_reason.as_deref() == Some(oidc::CANCEL_TIMEOUT_REASON)
        ));
        vibe_rs::oidc_migration::apply_event(&mut app, &mig_client, failed_ev);
        assert!(app.oidc_migration.open);
        assert!(matches!(
            app.oidc_migration.phase,
            vibe_rs::oidc_migration::Phase::Prompt
        ));
        assert!(tel_rx.try_recv().is_err());
        assert!(
            !vibe_rs::oidc_migration::cache::is_suppressed(vibe_rs::utils::now_unix()),
            "soft-mode cancel_timeout must not record a 7-day cooldown"
        );

        let completed_ev = timeout(Duration::from_secs(4), async {
            while let Some(ev) = mig_rx.recv().await {
                if let vibe_rs::ui_event::UiEvent::OidcMigration(m) = ev {
                    if m.generation == 2 {
                        return m;
                    }
                }
            }
            panic!("migration channel closed before late OidcCompleted");
        })
        .await
        .expect("late completion must arrive on replacement migration generation 2");
        assert!(matches!(
            completed_ev.event,
            SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                stored_api_key_removal: Some(StoredApiKeyRemoval::Removed),
                ..
            }
        ));
        vibe_rs::oidc_migration::apply_event(&mut app, &mig_client, completed_ev);
        assert!(!app.oidc_migration.open);
        assert_eq!(
            mig_client.cli_auth_mechanism(),
            Some(CliAuthMechanism::Oidc)
        );
    };

    let recovery_fut = async {
        let (rec_tx, mut rec_rx) = tokio::sync::mpsc::channel(16);
        let rcancel1 = oidc::spawn_recovery(rec_client.clone(), rec_tx.clone(), 1);
        timeout(Duration::from_secs(2), async {
            while let Some(ev) = rec_rx.recv().await {
                if let vibe_rs::ui_event::UiEvent::OidcRecovery(r) = ev {
                    if matches!(r.event, SignInEvent::StatusChanged(SignInStatus::Waiting)) {
                        break;
                    }
                }
            }
        })
        .await
        .unwrap();
        let rprev = rcancel1.cancel_and_take_done();
        let rcancel2 = oidc::spawn_recovery_with_flow(
            rec_client.clone(),
            rec_tx,
            2,
            Some(OidcFlow::Device),
            rprev,
        );
        let mut app = vibe_rs::app::App::default();
        let (tel_tx, mut tel_rx) = tokio::sync::mpsc::channel(16);
        app.telemetry_tx = Some(tel_tx);
        app.oidc_recovery.open = true;
        app.oidc_recovery.generation = 2;
        app.oidc_recovery.cancel = Some(rcancel2);
        app.oidc_recovery.phase =
            vibe_rs::oidc_recovery::Phase::SigningIn(vibe_rs::oidc_recovery::SignInView {
                is_device_flow: true,
                status: "Starting device sign-in...".into(),
                ..Default::default()
            });
        let failed = timeout(Duration::from_secs(8), async {
            while let Some(ev) = rec_rx.recv().await {
                if let vibe_rs::ui_event::UiEvent::OidcRecovery(r) = ev {
                    if r.generation == 2 {
                        return r;
                    }
                }
            }
            panic!("recovery channel closed before cancel_timeout");
        })
        .await
        .unwrap();
        assert!(matches!(
            &failed.event,
            SignInEvent::Failed { error_reason, .. }
                if error_reason.as_deref() == Some(oidc::CANCEL_TIMEOUT_REASON)
        ));
        vibe_rs::oidc_recovery::apply_event(&mut app, &rec_client, failed);
        assert!(app.oidc_recovery.open);
        assert!(matches!(
            app.oidc_recovery.phase,
            vibe_rs::oidc_recovery::Phase::Prompt
        ));
        assert!(app.oidc_recovery.cancel.is_some());
        assert_eq!(app.oidc_recovery.generation, 2);
        assert!(tel_rx.try_recv().is_err());

        let completed = timeout(Duration::from_secs(4), async {
            while let Some(ev) = rec_rx.recv().await {
                if let vibe_rs::ui_event::UiEvent::OidcRecovery(r) = ev {
                    if r.generation == 2 {
                        return r;
                    }
                }
            }
            panic!("recovery channel closed before late OidcCompleted");
        })
        .await
        .expect("late completion must arrive on replacement recovery generation 2");
        assert!(matches!(
            completed.event,
            SignInEvent::OidcCompleted {
                cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
                ..
            }
        ));
        vibe_rs::oidc_recovery::apply_event(&mut app, &rec_client, completed);
        assert!(!app.oidc_recovery.open);
        assert_eq!(
            rec_client.cli_auth_mechanism(),
            Some(CliAuthMechanism::Oidc)
        );
    };

    tokio::join!(wizard_fut, migration_fut, recovery_fut);
}

#[test]
#[ignore]
fn server_multi_tenant_with_late_cancel_completion() {
    use std::io::BufRead;
    let mut requests: Vec<Value> = Vec::new();
    let mut stalled_cancel_id: Option<Value> = None;
    for line in std::io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.unwrap()).unwrap();
        let method = msg["method"].as_str().unwrap_or_default().to_owned();
        let Some(id) = msg.get("id").cloned() else {
            continue;
        };
        if method == "test/requests" {
            crate::common::self_exec::reply(&id, json!({"requests": requests}));
            continue;
        }
        let params = msg.get("params").cloned().unwrap_or(Value::Null);
        requests.push(json!({"method": method, "params": params}));
        match method.as_str() {
            "setup/oidc-start" if params.get("flow").and_then(Value::as_str) == Some("device") => {
                crate::common::self_exec::reply(
                    &id,
                    json!({"attemptId": "device-multi-tenant", "flow": "device"}),
                );
            }
            "setup/oidc-start" => {
                crate::common::self_exec::reply(&id, json!({"attemptId": "browser-slow-cancel"}));
            }
            "setup/oidc-poll"
                if params.get("attemptId").and_then(Value::as_str)
                    == Some("device-multi-tenant") =>
            {
                crate::common::self_exec::reply(
                    &id,
                    json!({
                        "status": "completed",
                        "authorizationUrl": null,
                        "verificationUri": "https://auth.mistral.ai/device",
                        "userCode": "MTEN-7483",
                        "expiresIn": 600,
                        "cliAuthMechanism": "oidc",
                    }),
                );
            }
            "setup/oidc-poll" => {
                crate::common::self_exec::reply(
                    &id,
                    json!({
                        "status": "waiting",
                        "authorizationUrl": "https://auth.mistral.ai/authorize?state=slow-mt",
                    }),
                );
            }
            // Hold browser cancel open until the replacement device flow reaches TenantSelection.
            "setup/oidc-cancel"
                if params.get("attemptId").and_then(Value::as_str)
                    == Some("browser-slow-cancel") =>
            {
                stalled_cancel_id = Some(id);
            }
            "setup/oidc-list-tenants" => {
                crate::common::self_exec::reply(
                    &id,
                    json!({
                        "tenants": [
                            {
                                "organizationId": "org-1",
                                "organizationName": "Alpha",
                                "workspaceId": "ws-1",
                                "workspaceName": "Main"
                            },
                            {
                                "organizationId": "org-2",
                                "organizationName": "Beta",
                                "workspaceId": "ws-2",
                                "workspaceName": "Dev"
                            }
                        ],
                        "suggested": {"organizationId": "org-1", "workspaceId": "ws-1"}
                    }),
                );
            }
            "test/release-late-cancel" => {
                if let Some(cancel_id) = stalled_cancel_id.take() {
                    crate::common::self_exec::reply(
                        &cancel_id,
                        json!({
                            "cliAuthMechanism": "oidc",
                            "storageNotice": "late cancel from previous attempt",
                        }),
                    );
                }
                crate::common::self_exec::reply(&id, json!({}));
            }
            _ => crate::common::self_exec::reply(&id, json!({})),
        }
    }
}

#[tokio::test]
async fn wizard_late_oidc_completed_on_tenant_selection_is_ignored_and_preserves_picker() {
    use vibe_rs::setup::wizard::sign_in::apply_wizard_sign_in_event;
    use vibe_rs::setup::wizard::{actions, Action, OnboardingState, Screen};

    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!(
        "server_multi_tenant_with_late_cancel_completion"
    ))
    .await;

    // 1. Browser attempt 1 starts, then switches to device flow while browser cancel stalls >5s.
    let mut handle1 = oidc::spawn(client.clone());
    waiting(&mut handle1).await;
    let prev1 = handle1.cancel_and_take_done();
    let mut handle2 = oidc::spawn_with_flow(client.clone(), Some(OidcFlow::Device), prev1);
    match timeout(Duration::from_secs(8), handle2.recv())
        .await
        .unwrap()
    {
        Some(SignInEvent::Failed { error_reason, .. }) => {
            assert_eq!(error_reason.as_deref(), Some(oidc::CANCEL_TIMEOUT_REASON));
        }
        other => panic!("expected cancel_timeout Failed, got {other:?}"),
    }

    // 2. User retries device flow: LateSink redirects to handle3, which completes immediately.
    let prev2 = handle2.cancel_and_take_done();
    let mut sign_in_rx = Some(oidc::spawn_with_flow(
        client.clone(),
        Some(OidcFlow::Device),
        prev2,
    ));
    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    wizard.context.oidc_enabled = true;
    timeout(Duration::from_secs(3), async {
        while let Some(ev) = sign_in_rx.as_mut().unwrap().recv().await {
            apply_wizard_sign_in_event(&mut wizard, ev);
            if wizard.browser_sign_in.finished.is_some() {
                break;
            }
        }
    })
    .await
    .expect("device replacement flow must deliver OidcCompleted");

    // 3. Dwell fires Action::CompleteOidc -> clears sign_in_rx and lands on TenantSelection.
    let (_, action) = wizard.browser_sign_in.finished.take().expect("dwell armed");
    assert!(
        actions::handle_onboarding_action(&mut wizard, &mut sign_in_rx, &client, action)
            .await
            .is_none()
    );
    assert!(
        sign_in_rx.is_none(),
        "CompleteOidc must drop sign_in_rx so LateSink cannot deliver events on TenantSelection"
    );
    assert_eq!(wizard.screen, Screen::TenantSelection);
    assert_eq!(wizard.tenant_picker.org_list.selected(), 0);

    // 4. User moves selection in tenant_picker, then attempt 1's stalled cancel replies Completed.
    wizard.tenant_picker.org_list.select(1);
    let _ = client.request("test/release-late-cancel", json!({})).await;
    tokio::time::sleep(Duration::from_millis(100)).await;

    // Defense-in-depth: even direct delivery of a late OidcCompleted or duplicate CompleteOidc is ignored.
    assert!(!apply_wizard_sign_in_event(
        &mut wizard,
        SignInEvent::OidcCompleted {
            cli_auth_mechanism: Some(CliAuthMechanism::Oidc),
            stored_api_key_removal: None,
            shell_api_key_preserved: false,
            storage_notice: Some("late cancel from previous attempt".into()),
        },
    ));
    assert!(wizard.browser_sign_in.finished.is_none());
    assert!(actions::handle_onboarding_action(
        &mut wizard,
        &mut sign_in_rx,
        &client,
        Action::CompleteOidc(Some(CliAuthMechanism::Oidc), None),
    )
    .await
    .is_none());

    assert_eq!(wizard.screen, Screen::TenantSelection);
    assert_eq!(
        wizard.tenant_picker.org_list.selected(),
        1,
        "late OidcCompleted must not reset user selection in tenant_picker"
    );
    let list_calls = fake_server::params_of(&client, oidc::SETUP_OIDC_LIST_TENANTS).await;
    assert_eq!(
        list_calls.len(),
        1,
        "setup/oidc-list-tenants must only run once: {list_calls:?}"
    );
}

#[tokio::test]
async fn cancelling_in_flight_start_keeps_work_tracked_until_late_cancel_finishes() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("server_delayed_start_and_cancel")).await;
    assert!(vibe_rs::work::idle());

    let handle = oidc::spawn(client.clone());
    tokio::time::sleep(Duration::from_millis(50)).await;
    let done = handle.cancel_and_take_done().unwrap();
    timeout(Duration::from_secs(1), done.wait()).await.unwrap();

    // Handoff resolved immediately, while late-start cancel cleanup stays tracked in `work`.
    assert!(
        !vibe_rs::work::idle(),
        "late start cleanup must stay tracked until setup/oidc-cancel completes"
    );
    timeout(Duration::from_secs(3), async {
        while !vibe_rs::work::idle() {
            vibe_rs::work::finished().await;
        }
    })
    .await
    .expect("tracked late start cleanup must finish promptly");

    let requests = fake_server::requests(&client).await;
    assert!(
        requests.iter().any(|r| {
            r["method"] == oidc::SETUP_OIDC_CANCEL && r["params"]["attemptId"] == "delayed-start-1"
        }),
        "setup/oidc-cancel must have completed before work became idle: {requests:?}"
    );
}
