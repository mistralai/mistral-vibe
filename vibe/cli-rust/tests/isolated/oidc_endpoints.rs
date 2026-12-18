//! First-party audio credential swaps through a fake app-server.

use serde_json::json;
use vibe_rs::credentials::{oidc, resolve_api_key, resolve_request_credential, RequestCredential};
use vibe_rs::server::CliAuthMechanism;
use vibe_rs::setup::wizard::{actions, Action, OnboardingState};

use crate::onboarding_common::{fake_server, sandbox};

#[test]
#[ignore]
fn headers_server() {
    fake_server::serve_scripted(|method, msg| {
        Ok(match method {
            "initialize" => json!({
                "serverInfo": {"name": "fake", "version": "1"},
                "cliAuthMechanism": "oidc",
            }),
            "platformCredentials/headers" => {
                assert!(msg["params"]["url"].as_str().is_some());
                json!({"headers": {"Authorization": "Bearer id-token", "x-external-organization-id": "org"}})
            }
            "setup/store-credential" => {
                json!({"outcome": "completed", "cliAuthMechanism": "api_key"})
            }
            "setup/submit-choices" => json!({"outcome": "completed"}),
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn api_key_bound_server() {
    fake_server::serve_scripted(|method, _| {
        Ok(match method {
            "initialize" => json!({
                "serverInfo": {"name": "fake", "version": "1"},
                "cliAuthMechanism": "api_key",
            }),
            "setup/store-credential" => {
                json!({"outcome": "completed", "cliAuthMechanism": "api_key"})
            }
            "setup/submit-choices" => json!({"outcome": "completed"}),
            _ => json!({}),
        })
    });
}

#[test]
#[ignore]
fn rejected_server() {
    fake_server::serve_scripted(|_, _| {
        Err(json!({"code": -32602, "message": "re-login required"}))
    });
}

#[test]
#[ignore]
fn unauthorized_after_refresh_server() {
    fake_server::serve_scripted(|_, _| {
        Err(json!({
            "code": "unauthorized",
            "message": "Vibe couldn't authenticate you. Update Vibe or sign in again.",
            "data": {"reason": "unauthorized_after_refresh"},
        }))
    });
}

#[tokio::test]
async fn rust_audio_uses_server_oidc_headers_instead_of_saved_key() {
    let _sandbox = sandbox::sandbox();
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "true");
    std::env::set_var("MISTRAL_API_KEY", "ignored-api-key");
    assert_eq!(
        resolve_request_credential("MISTRAL_API_KEY", None),
        Some(RequestCredential::Oidc)
    );
    let (client, _child) = fake_server::spawn(&test_name!("headers_server")).await;
    for url in [
        "https://api.mistral.ai/v1/audio/speech",
        "wss://api.mistral.ai/v1/audio/transcriptions/realtime",
    ] {
        let headers = oidc::headers(Some(&client), url, &RequestCredential::Oidc)
            .await
            .unwrap();
        assert_eq!(headers["Authorization"], "Bearer id-token");
        assert_eq!(headers["x-external-organization-id"], "org");
    }
    let requests = fake_server::requests(&client).await;
    assert_eq!(
        requests
            .iter()
            .filter(|r| r["method"] == "platformCredentials/headers")
            .count(),
        2
    );
}

#[tokio::test]
async fn oidc_failure_never_falls_back_to_api_key() {
    let _sandbox = sandbox::sandbox();
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "1");
    std::env::set_var("MISTRAL_API_KEY", "ignored-api-key");
    let (client, _child) = fake_server::spawn(&test_name!("rejected_server")).await;
    assert!(oidc::headers(
        Some(&client),
        "https://api.mistral.ai",
        &RequestCredential::Oidc
    )
    .await
    .is_err());
    assert!(
        oidc::headers(None, "https://api.mistral.ai", &RequestCredential::Oidc)
            .await
            .is_err()
    );
}

#[tokio::test]
async fn audio_says_update_or_sign_in_after_a_refused_refresh() {
    let _sandbox = sandbox::sandbox();
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "1");
    let (client, _child) =
        fake_server::spawn(&test_name!("unauthorized_after_refresh_server")).await;
    let error = oidc::headers(
        Some(&client),
        "https://api.mistral.ai",
        &RequestCredential::Oidc,
    )
    .await
    .unwrap_err();
    assert_eq!(
        error,
        "Vibe couldn't authenticate you. Update Vibe or sign in again."
    );
    let (rejected, _rejected_child) = fake_server::spawn(&test_name!("rejected_server")).await;
    let error = oidc::headers(
        Some(&rejected),
        "https://api.mistral.ai",
        &RequestCredential::Oidc,
    )
    .await
    .unwrap_err();
    assert_eq!(
        error,
        "OIDC credential resolution failed; explicitly re-login"
    );
}

#[tokio::test]
async fn api_key_mode_and_custom_providers_do_not_call_oidc_rpc() {
    let _sandbox = sandbox::sandbox();
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "0");
    std::env::set_var("MISTRAL_API_KEY", "api-key");
    assert_eq!(
        resolve_api_key("MISTRAL_API_KEY").as_deref(),
        Some("api-key")
    );
    let headers = oidc::headers(
        None,
        "https://api.mistral.ai",
        &RequestCredential::ApiKey("api-key".into()),
    )
    .await
    .unwrap();
    assert_eq!(headers["Authorization"], "Bearer api-key");
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "true");
    std::env::set_var("CUSTOM_API_KEY", "custom-key");
    assert_eq!(
        resolve_api_key("CUSTOM_API_KEY").as_deref(),
        Some("custom-key")
    );
}

#[tokio::test]
async fn tts_posts_resolved_oidc_headers_and_receives_audio() {
    use std::io::{Read, Write};
    let _sandbox = sandbox::sandbox();
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "true");
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let server = std::thread::spawn(move || {
        let (mut socket, _) = listener.accept().unwrap();
        socket
            .set_read_timeout(Some(std::time::Duration::from_secs(5)))
            .unwrap();
        let mut bytes = [0; 8192];
        let count = socket.read(&mut bytes).unwrap();
        let request = String::from_utf8_lossy(&bytes[..count]).to_lowercase();
        assert!(request.contains("authorization: bearer id-token"));
        assert!(request.contains("x-external-organization-id: org"));
        assert!(!request.contains("vibe-cli-oidc"));
        let body = r#"{"audio_data":"aGVsbG8="}"#;
        write!(socket, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
    });
    let (client, _child) = fake_server::spawn(&test_name!("headers_server")).await;
    let cfg = vibe_rs::tts::SpeechConfig {
        name: "model".into(),
        voice: "voice".into(),
        response_format: "wav".into(),
        api_base: format!("http://{address}"),
        api_key_env_var: "MISTRAL_API_KEY".into(),
    };
    let audio = vibe_rs::tts::speak(
        &cfg,
        Some(&client),
        &RequestCredential::Oidc,
        "hello",
        json!({}),
    )
    .await
    .unwrap();
    assert_eq!(audio, b"hello");
    server.join().unwrap();
}

#[tokio::test]
#[allow(clippy::result_large_err)]
async fn transcription_handshake_sends_resolved_oidc_headers() {
    use futures::SinkExt;
    use tokio::sync::mpsc;
    use tokio_tungstenite::tungstenite::Message;
    let _sandbox = sandbox::sandbox();
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "true");
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        let (stream, _) = listener.accept().await.unwrap();
        let mut websocket = tokio_tungstenite::accept_hdr_async(
            stream,
            |request: &tokio_tungstenite::tungstenite::handshake::server::Request, response| {
                assert_eq!(request.headers()["authorization"], "Bearer id-token");
                assert_eq!(request.headers()["x-external-organization-id"], "org");
                Ok(response)
            },
        )
        .await
        .unwrap();
        websocket
            .send(Message::Text(
                r#"{"type":"transcription.text.delta","text":"hello"}"#.into(),
            ))
            .await
            .unwrap();
        websocket
            .send(Message::Text(r#"{"type":"transcription.done"}"#.into()))
            .await
            .unwrap();
    });
    let (client, _child) = fake_server::spawn(&test_name!("headers_server")).await;
    let cfg = vibe_rs::voice::TranscriptionConfig {
        name: "model".into(),
        sample_rate: 16000,
        encoding: "pcm_s16le".into(),
        target_streaming_delay_ms: 200,
        api_base: format!("ws://{address}"),
        api_key_env_var: "MISTRAL_API_KEY".into(),
    };
    let (_chunks, chunks_rx) = mpsc::unbounded_channel();
    let (events, _events_rx) = mpsc::channel(8);
    assert!(vibe_rs::voice::transcribe::transcribe(
        &cfg,
        Some(&client),
        &RequestCredential::Oidc,
        16000,
        chunks_rx,
        &events
    )
    .await
    .unwrap());
    server.await.unwrap();
}

#[tokio::test]
async fn manual_key_submission_in_oidc_mode_sends_no_authenticated_request() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("headers_server")).await;
    let mut wizard = OnboardingState::default();
    wizard.context.oidc_enabled = true;
    wizard.context.provider.allow_mistral_api_key_setup = Some(false);
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::SubmitApiKey("ignored-key".into()),
    )
    .await;
    assert!(close.is_none());
    assert!(matches!(
        wizard.api_key_input.validation,
        vibe_rs::setup::wizard::ValidationState::Invalid(_)
    ));
    assert!(fake_server::requests(&client)
        .await
        .iter()
        .all(|r| r["method"] != "setup/store-credential"));
}

#[tokio::test]
async fn manual_key_submission_succeeds_when_server_allows_api_key_under_oidc_flag() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("api_key_bound_server")).await;
    vibe_rs::startup::initialize_connection(&client)
        .await
        .unwrap();
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    let mut wizard = OnboardingState::default();
    wizard.context.oidc_enabled = true;
    wizard.context.provider.allow_mistral_api_key_setup = Some(true);
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::SubmitApiKey("allowed-key".into()),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed(..))));
    let requests = fake_server::requests(&client).await;
    assert!(requests
        .iter()
        .any(|r| r["method"] == "setup/store-credential"));
}

#[tokio::test]
async fn initialize_binds_mechanism_and_setup_rebinds_connection_state() {
    let _sandbox = sandbox::sandbox();
    // Rollout flag off, server bound to OIDC (persisted rollback case).
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "0");
    std::env::set_var("MISTRAL_API_KEY", "ambient-api-key");
    let (client, _child) = fake_server::spawn(&test_name!("headers_server")).await;
    vibe_rs::startup::initialize_connection(&client)
        .await
        .unwrap();
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
    assert_eq!(
        resolve_request_credential("MISTRAL_API_KEY", Some(&client)),
        Some(RequestCredential::Oidc)
    );

    // Explicit Mistral API-key setup on the same connection rebinds it to ApiKey.
    let mut wizard = OnboardingState::default();
    wizard.context.provider.allow_mistral_api_key_setup = Some(true);
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::SubmitApiKey("fresh-key".into()),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed(..))));
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert_eq!(
        resolve_request_credential("MISTRAL_API_KEY", Some(&client)),
        Some(RequestCredential::ApiKey("ambient-api-key".into()))
    );

    // Explicit OIDC completion on the same connection rebinds it back to Oidc
    // from the server's authoritative poll response.
    let mut oidc_wizard = OnboardingState::default();
    oidc_wizard.context.oidc_enabled = true;
    let close = actions::handle_onboarding_action(
        &mut oidc_wizard,
        &mut None,
        &client,
        Action::CompleteOidc(Some(CliAuthMechanism::Oidc), None),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed(..))));
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::Oidc));
    assert_eq!(
        resolve_request_credential("MISTRAL_API_KEY", Some(&client)),
        Some(RequestCredential::Oidc)
    );
}

#[tokio::test]
async fn complete_oidc_does_not_rebind_without_server_confirmation_or_on_submit_failure() {
    let _sandbox = sandbox::sandbox();
    // Server bound to ApiKey; when poll omits cliAuthMechanism, client keeps ApiKey.
    let (client, _child) = fake_server::spawn(&test_name!("api_key_bound_server")).await;
    vibe_rs::startup::initialize_connection(&client)
        .await
        .unwrap();
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    let mut wizard = OnboardingState::default();
    wizard.context.oidc_enabled = true;
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::CompleteOidc(None, None),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed(..))));
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));

    // When setup/submit-choices fails, client keeps ApiKey even if poll reported Oidc.
    let (failing, _failing_child) = fake_server::spawn(&test_name!("rejected_server")).await;
    failing.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    let mut failing_wizard = OnboardingState::default();
    failing_wizard.context.oidc_enabled = true;
    let close = actions::handle_onboarding_action(
        &mut failing_wizard,
        &mut None,
        &failing,
        Action::CompleteOidc(Some(CliAuthMechanism::Oidc), None),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::SetupFailed(_))));
    assert_eq!(failing.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
}

#[tokio::test]
async fn api_key_bound_connection_ignores_oidc_flag_for_audio_resolution() {
    let _sandbox = sandbox::sandbox();
    std::env::set_var("VIBE_CLI_OIDC_ENABLED", "true");
    std::env::set_var("MISTRAL_API_KEY", "persisted-api-key");
    let (client, _child) = fake_server::spawn(&test_name!("api_key_bound_server")).await;
    vibe_rs::startup::initialize_connection(&client)
        .await
        .unwrap();
    assert_eq!(client.cli_auth_mechanism(), Some(CliAuthMechanism::ApiKey));
    assert_eq!(
        resolve_request_credential("MISTRAL_API_KEY", Some(&client)),
        Some(RequestCredential::ApiKey("persisted-api-key".into()))
    );
}

#[tokio::test]
async fn custom_domain_api_key_submission_succeeds_even_when_oidc_disallows_saas_key() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("api_key_bound_server")).await;
    let mut wizard = OnboardingState::default();
    wizard.context.oidc_enabled = true;
    wizard.context.provider.allow_mistral_api_key_setup = Some(false);
    wizard.context.provider.browser_auth_base_url = Some("https://console.acme.internal".into());
    wizard.context.provider.browser_auth_api_base_url =
        Some("https://console.acme.internal/api".into());
    wizard.context.console_base_url = "https://console.acme.internal".into();
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::SubmitApiKey("onprem-key".into()),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed { .. })));
    let requests = fake_server::requests(&client).await;
    assert!(requests
        .iter()
        .any(|r| r["method"] == "setup/store-credential" && r["params"]["customDomain"] == true));
}

#[tokio::test]
async fn split_horizon_default_console_api_key_submission_succeeds_under_oidc() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("api_key_bound_server")).await;
    let mut wizard = OnboardingState::default();
    wizard.context.oidc_enabled = true;
    wizard.context.provider.allow_mistral_api_key_setup = Some(false);
    wizard.context.provider.browser_auth_base_url = Some("https://console.mistral.ai".into());
    wizard.context.provider.browser_auth_api_base_url =
        Some("https://connector.acme.internal/api".into());
    wizard.context.provider.browser_auth_allow_origin_rewrite = true;
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::SubmitApiKey("split-horizon-key".into()),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed { .. })));
    let requests = fake_server::requests(&client).await;
    assert!(requests
        .iter()
        .any(|r| r["method"] == "setup/store-credential" && r["params"]["customDomain"] == true));
}

#[tokio::test]
async fn non_browser_proxy_using_mistral_env_var_is_not_blocked_by_oidc() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("api_key_bound_server")).await;
    let mut wizard = OnboardingState::default();
    wizard.context.oidc_enabled = true;
    // Server computes allow_mistral_api_key_setup per provider view: non-Mistral
    // proxies arrive with Some(true) even while the offered Mistral SaaS provider
    // carries Some(false).
    wizard.context.provider.allow_mistral_api_key_setup = Some(true);
    wizard.context.supports_browser_sign_in = false;
    wizard.context.provider.name = "mistral-proxy".into();
    wizard.context.provider.api_base = "https://proxy.acme.internal/v1".into();
    wizard.context.provider.browser_auth_base_url = None;
    wizard.context.provider.browser_auth_api_base_url = None;
    let close = actions::handle_onboarding_action(
        &mut wizard,
        &mut None,
        &client,
        Action::SubmitApiKey("proxy-key".into()),
    )
    .await;
    assert!(matches!(close, Some(actions::Close::Completed { .. })));
    let requests = fake_server::requests(&client).await;
    assert!(requests
        .iter()
        .any(|r| r["method"] == "setup/store-credential"
            && r["params"]["provider"] == "mistral-proxy"));
}

#[tokio::test]
async fn abort_sign_in_clears_running_and_armed_completion() {
    let _sandbox = sandbox::sandbox();
    let (client, _child) = fake_server::spawn(&test_name!("headers_server")).await;
    let mut wizard = OnboardingState::default();
    wizard.browser_sign_in.running = true;
    wizard.browser_sign_in.finished = Some((
        vibe_rs::clock::now(),
        Action::CompleteOidc(Some(CliAuthMechanism::Oidc), None),
    ));
    let close =
        actions::handle_onboarding_action(&mut wizard, &mut None, &client, Action::AbortSignIn)
            .await;
    assert!(close.is_none());
    assert!(!wizard.browser_sign_in.running);
    assert!(wizard.browser_sign_in.finished.is_none());
}
