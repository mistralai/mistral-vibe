//! The default-key probe, where an empty value reads as absent: absent,
//! empty, and set.

use vibe_rs::credentials::default_key_present;

/// `std::env::set_var` is process-global: the env-mutating tests serialize
/// (the credentials tests share this lock — they mutate the same vars).
pub(crate) static ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// The keyring stays disabled and `VIBE_HOME` points at an isolated empty dir
/// for the whole test binary: an absent env key must never read the
/// developer's real keychain or `~/.vibe` (the credentials tests reuse this).
pub(crate) fn locked_and_keyring_disabled() -> std::sync::MutexGuard<'static, ()> {
    static ISOLATED_HOME: std::sync::OnceLock<tempfile::TempDir> = std::sync::OnceLock::new();
    let guard = ENV_LOCK.lock().unwrap_or_else(|poison| poison.into_inner());
    std::env::set_var("VIBE_TEST_DISABLE_KEYRING", "1");
    let dir = ISOLATED_HOME.get_or_init(|| tempfile::tempdir().expect("isolated VIBE_HOME"));
    std::env::set_var("VIBE_HOME", dir.path());
    std::env::set_var("LOCALAPPDATA", dir.path().join("localappdata"));
    std::env::remove_var("VIBE_TOKEN_STORE");
    guard
}

/// Restore each var's prior value on drop: a blind `remove_var` leaks into later tests.
pub(crate) struct EnvRestore(Vec<(&'static str, Option<std::ffi::OsString>)>);

impl EnvRestore {
    /// Capture current values; call after the guard so the isolated home is what gets restored.
    pub(crate) fn new(vars: &[&'static str]) -> Self {
        Self(
            vars.iter()
                .map(|var| (*var, std::env::var_os(var)))
                .collect(),
        )
    }

    /// Capture prior values, then remove each var; Drop restores them.
    pub(crate) fn cleared(vars: &[&'static str]) -> Self {
        let restore = Self::new(vars);
        for var in vars {
            std::env::remove_var(var);
        }
        restore
    }
}

impl Drop for EnvRestore {
    fn drop(&mut self) {
        for (var, prior) in &self.0 {
            match prior {
                Some(value) => std::env::set_var(var, value),
                None => std::env::remove_var(var),
            }
        }
    }
}

#[test]
fn an_absent_key_reads_negative() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY"]);
    std::env::remove_var("MISTRAL_API_KEY");
    assert!(!default_key_present());
}

#[test]
fn an_empty_key_reads_absent() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY"]);
    // The dotenv load treats an empty shell value as unset, and so does the
    // probe: only a non-empty value may skip the pre-session check.
    std::env::set_var("MISTRAL_API_KEY", "");
    assert!(!default_key_present());
}

#[test]
fn a_set_key_reads_positive() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY"]);
    std::env::set_var("MISTRAL_API_KEY", "sk-mock-key");
    assert!(default_key_present());
}

#[test]
fn vibe_active_model_reads_positive_optimistically() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&["MISTRAL_API_KEY", "VIBE_ACTIVE_MODEL"]);
    std::env::remove_var("MISTRAL_API_KEY");
    // When VIBE_ACTIVE_MODEL is set (e.g. "local"), the active provider may
    // not need a key. The probe is optimistic: draw first, let the
    // handshake's typed MissingApiKey verdict be the backstop.
    std::env::set_var("VIBE_ACTIVE_MODEL", "local");
    assert!(default_key_present());
}

#[test]
fn stored_oidc_session_files_read_positive_and_respect_token_store() {
    let _guard = locked_and_keyring_disabled();
    let _restore = EnvRestore::new(&[
        "MISTRAL_API_KEY",
        "VIBE_HOME",
        "VIBE_TOKEN_STORE",
        "SSH_CONNECTION",
        "SSH_TTY",
        "SSH_CLIENT",
    ]);
    std::env::remove_var("MISTRAL_API_KEY");
    let home = tempfile::tempdir().unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    assert!(!default_key_present());

    // Persisted auth_mechanism=oidc reads positive without hitting keyring.
    std::fs::write(
        home.path().join("auth_mechanism.json"),
        r#"{"version":1,"mechanism":"oidc","source":"explicit"}"#,
    )
    .unwrap();
    assert!(default_key_present());

    // Memory token store never survives restart.
    std::env::set_var("VIBE_TOKEN_STORE", "memory");
    assert!(!default_key_present());
    std::env::remove_var("VIBE_TOKEN_STORE");

    // Persisted api_key without an API key stays negative even with a leftover
    // token file, in both default and explicit file token-store modes.
    std::fs::write(
        home.path().join("auth_mechanism.json"),
        r#"{"version":1,"mechanism":"api_key","source":"explicit"}"#,
    )
    .unwrap();
    std::fs::write(
        home.path().join("oidc_tokens.json"),
        r#"{"version":1,"entries":{"cli-oidc:v1:tokens":"{}"}}"#,
    )
    .unwrap();
    assert!(!default_key_present());
    std::env::set_var("VIBE_TOKEN_STORE", "file");
    assert!(!default_key_present());
    std::env::remove_var("VIBE_TOKEN_STORE");

    // Removing auth_mechanism.json lets a valid file-backed OIDC token entry read positive,
    // while corrupt/blank/unsupported-version files or unknown VIBE_TOKEN_STORE stay negative.
    std::fs::remove_file(home.path().join("auth_mechanism.json")).unwrap();
    assert!(default_key_present());
    std::env::set_var("VIBE_TOKEN_STORE", "file");
    assert!(default_key_present());
    std::env::set_var("VIBE_TOKEN_STORE", "unknown-backend");
    assert!(!default_key_present());
    std::env::remove_var("VIBE_TOKEN_STORE");

    // Auto-mode fallback entry reads positive on Linux (always) and macOS over SSH,
    // never in forced file/keyring modes or on macOS local GUI / Windows.
    for var in ["SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"] {
        std::env::remove_var(var);
    }
    std::fs::write(
        home.path().join("oidc_tokens.json"),
        r#"{"version":1,"entries":{"cli-oidc:v1:tokens:fallback":"{}"}}"#,
    )
    .unwrap();
    #[cfg(target_os = "linux")]
    assert!(default_key_present());
    #[cfg(target_os = "macos")]
    {
        assert!(!default_key_present());
        std::env::set_var("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22");
        assert!(default_key_present());
    }
    #[cfg(not(any(target_os = "macos", target_os = "linux")))]
    assert!(!default_key_present());
    std::env::set_var("VIBE_TOKEN_STORE", "file");
    assert!(!default_key_present());
    std::env::set_var("VIBE_TOKEN_STORE", "keyring");
    assert!(!default_key_present());
    std::env::remove_var("VIBE_TOKEN_STORE");
    std::env::remove_var("SSH_CONNECTION");
    for invalid_payload in [
        r#"{"version":1,"entries":{}}"#,
        r#"{"version":2,"entries":{"cli-oidc:v1:tokens":"{}"}}"#,
        r#"{"version":1,"entries":{"cli-oidc:v1:tokens":"   "}}"#,
        r#"{"version":1,"entries":{"cli-oidc:v1:tokens":"not-json"}}"#,
        "{corrupt-json",
    ] {
        std::fs::write(home.path().join("oidc_tokens.json"), invalid_payload).unwrap();
        assert!(
            !default_key_present(),
            "payload should be rejected: {invalid_payload}"
        );
    }
}
