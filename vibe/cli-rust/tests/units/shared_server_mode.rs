//! Which app server a launch runs on: its Sentry tags, its private child's variables, its reason.

use std::collections::BTreeMap;

use vibe_rs::shared_server::mode::{MODE_ENV, MODE_REASON_ENV};
use vibe_rs::shared_server::{ConnectReport, FallbackReason, Outcome, ServerMode, SpawnError};

fn tags(pairs: &[(&str, &str)]) -> BTreeMap<String, String> {
    pairs
        .iter()
        .map(|(key, value)| ((*key).to_owned(), (*value).to_owned()))
        .collect()
}

#[test]
fn a_shared_launch_is_tagged_shared_and_hands_no_variable() {
    let mode = ServerMode::Shared;

    assert_eq!(mode.tags(), tags(&[("app_server_mode", "shared")]));
    assert_eq!(mode.reason(), None);
    assert!(mode.child_env().is_empty());
}

#[test]
fn a_fallback_names_its_reason_to_sentry_and_to_its_private_child() {
    let mode = ServerMode::PrivateFallback("started_by_a_session".into());

    assert_eq!(
        mode.tags(),
        tags(&[
            ("app_server_mode", "private_fallback"),
            ("app_server_reason", "started_by_a_session"),
        ])
    );
    assert_eq!(
        mode.child_env(),
        vec![
            (MODE_ENV, "private_fallback".to_owned()),
            (MODE_REASON_ENV, "started_by_a_session".to_owned()),
        ]
    );
}

#[test]
fn a_gated_launch_names_its_gate() {
    let mode = ServerMode::Private(Some("flag_off"));

    assert_eq!(
        mode.tags(),
        tags(&[
            ("app_server_mode", "private"),
            ("app_server_reason", "flag_off")
        ])
    );
}

#[test]
fn a_launch_path_without_gates_is_private_without_a_reason() {
    let mode = ServerMode::default();

    assert_eq!(mode.tags(), tags(&[("app_server_mode", "private")]));
    assert_eq!(mode.child_env(), vec![(MODE_ENV, "private".to_owned())]);
}

#[test]
fn onboarding_moves_a_shared_launch_to_a_private_child_and_says_so() {
    let mode = ServerMode::Shared.after_onboarding();

    assert_eq!(
        mode.tags(),
        tags(&[
            ("app_server_mode", "private"),
            ("app_server_reason", "onboarding")
        ])
    );
    assert_eq!(
        mode.child_env(),
        vec![
            (MODE_ENV, "private".to_owned()),
            (MODE_REASON_ENV, "onboarding".to_owned()),
        ]
    );
}

#[test]
fn onboarding_keeps_why_a_launch_was_already_private() {
    let fallback = ServerMode::PrivateFallback("not_responding".into());
    let gated = ServerMode::Private(Some("flag_off"));

    assert_eq!(fallback.after_onboarding(), fallback);
    assert_eq!(gated.after_onboarding(), gated);
    assert_eq!(
        ServerMode::default().after_onboarding(),
        ServerMode::default()
    );
}

#[test]
fn only_a_fallback_has_a_fallback_code_and_it_is_the_closed_one() {
    let report = |outcome| ConnectReport {
        outcome,
        wait_ms: 0,
    };

    assert_eq!(report(Outcome::Connected).fallback_code(), None);
    assert_eq!(report(Outcome::Spawned).fallback_code(), None);
    let detail =
        FallbackReason::SpawnFailed("/Users/someone/vibe: denied".into(), SpawnError::Os(13));
    assert_eq!(
        report(Outcome::Fallback(detail)).fallback_code().as_deref(),
        Some("spawn_failed")
    );
}
