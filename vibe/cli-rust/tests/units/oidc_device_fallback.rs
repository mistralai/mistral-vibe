//! Unit tests for browser-to-device OIDC fallback wire parsing and UI notices.

use ratatui::backend::TestBackend;
use ratatui::Terminal;
use serde_json::json;

use vibe_rs::app::App;
use vibe_rs::oidc_migration::{self, Phase as MigrationPhase, SignInView as MigrationSignInView};
use vibe_rs::oidc_recovery::{self, Phase as RecoveryPhase, SignInView as RecoverySignInView};
use vibe_rs::setup::auth::oidc::{OidcPoll, OidcStatus};
use vibe_rs::setup::auth::sign_in_flow::{OidcFallbackReason, SignInEvent};
use vibe_rs::setup::wizard::paint;
use vibe_rs::setup::wizard::sign_in::apply_sign_in_event;
use vibe_rs::setup::wizard::{OnboardingState, Screen};
use vibe_rs::ui;

fn render_wizard(wizard: &mut OnboardingState) -> String {
    let mut app = App::default();
    let backend = TestBackend::new(90, 30);
    let mut terminal = Terminal::new(backend).unwrap();
    terminal
        .draw(|f| paint::draw(&mut app, wizard, f, f.area()))
        .unwrap();
    buffer_text(&terminal)
}

fn render_migration(app: &mut App) -> String {
    let backend = TestBackend::new(90, 20);
    let mut terminal = Terminal::new(backend).unwrap();
    terminal
        .draw(|f| ui::oidc_migration::draw(app, f, f.area()))
        .unwrap();
    buffer_text(&terminal)
}

fn render_recovery(app: &mut App) -> String {
    let backend = TestBackend::new(90, 20);
    let mut terminal = Terminal::new(backend).unwrap();
    terminal
        .draw(|f| ui::oidc_recovery::draw(app, f, f.area()))
        .unwrap();
    buffer_text(&terminal)
}

fn buffer_text(terminal: &Terminal<TestBackend>) -> String {
    let buf = terminal.backend().buffer();
    (0..buf.area.height)
        .map(|y| {
            (0..buf.area.width)
                .map(|x| buf[(x, y)].symbol())
                .collect::<String>()
        })
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn oidc_poll_deserializes_fallback_reason_and_ignores_unknown_values() {
    let poll: OidcPoll = serde_json::from_value(json!({
        "status": "waiting",
        "authorizationUrl": null,
        "detail": null,
        "verificationUri": "https://auth.mistral.ai/device",
        "userCode": "WDJB-MJHT",
        "fallbackReason": "callback_bind_error",
    }))
    .unwrap();
    assert_eq!(poll.status, OidcStatus::Waiting);
    assert_eq!(
        poll.fallback_reason
            .as_deref()
            .and_then(OidcFallbackReason::from_wire),
        Some(OidcFallbackReason::CallbackBindError)
    );
    assert_eq!(OidcFallbackReason::from_wire("future_unknown_reason"), None);
}

#[test]
fn wizard_shows_fallback_notice_only_when_fallback_reason_is_present() {
    let mut wizard = OnboardingState {
        open: true,
        screen: Screen::BrowserSignIn,
        ..Default::default()
    };
    apply_sign_in_event(
        &mut wizard.browser_sign_in,
        SignInEvent::DeviceCodeReady {
            verification_uri: "https://auth.mistral.ai/device".into(),
            verification_uri_complete: None,
            user_code: "WDJB-MJHT".into(),
            fallback_reason: Some(OidcFallbackReason::CallbackBindError),
        },
    );
    let fallback_frame = render_wizard(&mut wizard);
    assert!(fallback_frame.contains(OidcFallbackReason::CallbackBindError.notice()));
    assert!(fallback_frame.contains("WDJB-MJHT"));

    apply_sign_in_event(
        &mut wizard.browser_sign_in,
        SignInEvent::DeviceCodeReady {
            verification_uri: "https://auth.mistral.ai/device".into(),
            verification_uri_complete: None,
            user_code: "WDJB-MJHT".into(),
            fallback_reason: None,
        },
    );
    let normal_frame = render_wizard(&mut wizard);
    assert!(!normal_frame.contains(OidcFallbackReason::CallbackBindError.notice()));
    assert!(normal_frame.contains("Open the link below on any device and enter the code"));
}

#[test]
fn migration_and_recovery_draw_fallback_notice_for_device_code() {
    let mut migration_app = App {
        oidc_migration: oidc_migration::OidcMigrationApp {
            open: true,
            phase: MigrationPhase::SigningIn(MigrationSignInView {
                is_device_flow: true,
                verification_uri: Some("https://auth.mistral.ai/device".into()),
                user_code: Some("WDJB-MJHT".into()),
                fallback_reason: Some(OidcFallbackReason::CallbackBindError),
                status: "Waiting for authorization...".into(),
                ..Default::default()
            }),
            ..Default::default()
        },
        ..Default::default()
    };
    let migration_frame = render_migration(&mut migration_app);
    assert!(migration_frame.contains(OidcFallbackReason::CallbackBindError.notice()));
    assert!(migration_frame.contains("WDJB-MJHT"));

    let mut recovery_app = App {
        oidc_recovery: oidc_recovery::OidcRecoveryApp {
            open: true,
            phase: RecoveryPhase::SigningIn(RecoverySignInView {
                is_device_flow: true,
                verification_uri: Some("https://auth.mistral.ai/device".into()),
                user_code: Some("WDJB-MJHT".into()),
                fallback_reason: Some(OidcFallbackReason::CallbackBindError),
                status: "Waiting for authorization...".into(),
                ..Default::default()
            }),
            ..Default::default()
        },
        ..Default::default()
    };
    let recovery_frame = render_recovery(&mut recovery_app);
    assert!(recovery_frame.contains(OidcFallbackReason::CallbackBindError.notice()));
    assert!(recovery_frame.contains("WDJB-MJHT"));
}
