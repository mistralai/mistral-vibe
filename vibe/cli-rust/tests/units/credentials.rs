//! The credential read model: env first, empty
//! reads as absent. The live-keyring lookup itself is not unit-tested
//! against a real keychain — e2e runs pin `VIBE_TEST_DISABLE_KEYRING=1`.

use super::setup_probe::{locked_and_keyring_disabled, EnvRestore};
use vibe_rs::credentials::{oidc, resolve_api_key, resolve_request_credential, RequestCredential};
use vibe_rs::server::{CliAuthMechanism, Client};

#[test]
fn a_non_empty_env_value_resolves() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY"]);
    std::env::set_var("MISTRAL_API_KEY", "sk-mock-key");
    // Env wins over the keyring (trivially: the keyring is disabled here).
    assert_eq!(
        resolve_api_key("MISTRAL_API_KEY").as_deref(),
        Some("sk-mock-key")
    );
}

#[test]
fn an_absent_env_value_reads_keyless() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY"]);
    std::env::remove_var("MISTRAL_API_KEY");
    assert_eq!(resolve_api_key("MISTRAL_API_KEY"), None);
}

#[test]
fn an_empty_env_value_reads_absent() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY"]);
    // An empty value falls through, here to a disabled
    // keyring, so the read is keyless.
    std::env::set_var("MISTRAL_API_KEY", "");
    assert_eq!(resolve_api_key("MISTRAL_API_KEY"), None);
}

/// A non-UTF-8 value counts as present, so the read
/// is lossy rather than absent (unix-only: it takes an `OsString` from bytes).
#[test]
#[cfg(unix)]
fn a_non_utf8_env_value_resolves_lossily() {
    use std::os::unix::ffi::OsStringExt;
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY"]);
    std::env::set_var(
        "MISTRAL_API_KEY",
        std::ffi::OsString::from_vec(vec![0xff, b'k']),
    );
    assert_eq!(
        resolve_api_key("MISTRAL_API_KEY").as_deref(),
        Some("\u{fffd}k")
    );
}

#[test]
fn bound_oidc_mechanism_uses_oidc_for_mistral_only() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY", "CUSTOM_API_KEY"]);
    std::env::set_var("MISTRAL_API_KEY", "ambient-api-key");
    let client = Client::stub();
    client.set_cli_auth_mechanism(CliAuthMechanism::Oidc);
    assert_eq!(
        resolve_request_credential("MISTRAL_API_KEY", Some(&client)),
        Some(RequestCredential::Oidc)
    );
    // Custom providers never use CLI OIDC.
    std::env::set_var("CUSTOM_API_KEY", "custom-key");
    assert_eq!(
        resolve_request_credential("CUSTOM_API_KEY", Some(&client)),
        Some(RequestCredential::ApiKey("custom-key".into()))
    );
}

#[test]
fn bound_api_key_mechanism_uses_api_key_and_unbound_defaults_to_oidc() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY"]);
    std::env::set_var("MISTRAL_API_KEY", "persisted-api-key");
    let client = Client::stub();
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    assert_eq!(
        resolve_request_credential("MISTRAL_API_KEY", Some(&client)),
        Some(RequestCredential::ApiKey("persisted-api-key".into()))
    );
    // Unbound client (pre-initialize or legacy server) defaults to OIDC.
    let legacy = Client::stub();
    assert_eq!(
        resolve_request_credential("MISTRAL_API_KEY", Some(&legacy)),
        Some(RequestCredential::Oidc)
    );
    assert!(oidc::uses_oidc_for_client(None));
}

#[test]
fn has_stored_oidc_session_detects_auto_fallback_bundle_only_in_auto_mode() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&[
        "VIBE_HOME",
        "VIBE_TOKEN_STORE",
        "SSH_CONNECTION",
        "SSH_TTY",
        "SSH_CLIENT",
    ]);
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    std::env::remove_var("VIBE_TOKEN_STORE");
    for var in ["SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"] {
        std::env::remove_var(var);
    }
    std::fs::write(
        home.path().join("oidc_tokens.json"),
        r#"{"version":1,"entries":{"cli-oidc:v1:tokens:fallback":"{}"}}"#,
    )
    .unwrap();

    #[cfg(target_os = "macos")]
    {
        assert!(!oidc::has_stored_oidc_session());
        std::env::set_var("SSH_CONNECTION", "   ");
        assert!(!oidc::has_stored_oidc_session());
        std::env::set_var("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22");
        assert!(oidc::has_stored_oidc_session());
    }

    #[cfg(target_os = "linux")]
    {
        assert!(oidc::has_stored_oidc_session());
        std::env::set_var("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22");
        assert!(oidc::has_stored_oidc_session());
    }

    #[cfg(not(any(target_os = "macos", target_os = "linux")))]
    {
        assert!(!oidc::has_stored_oidc_session());
        std::env::set_var("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22");
        assert!(!oidc::has_stored_oidc_session());
    }

    for store in ["file", "keyring", "memory"] {
        std::env::set_var("VIBE_TOKEN_STORE", store);
        assert!(
            !oidc::has_stored_oidc_session(),
            "fallback entry should not match explicit VIBE_TOKEN_STORE={store}"
        );
    }
}
