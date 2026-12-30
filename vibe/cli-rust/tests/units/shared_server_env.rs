//! Shared app server: the allow-list of variables the detached server starts with.

use std::ffi::{OsStr, OsString};

use vibe_rs::shared_server::server_env::{allowed, is_allowed};

fn kept(name: &str) -> bool {
    is_allowed(OsStr::new(name))
}

#[test]
fn a_terminal_secret_never_reaches_the_server() {
    for name in [
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "KUBECONFIG",
        "AWS_PROFILE",
        "AWS_SECRET_ACCESS_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "DATABASE_URL",
        "SSH_AUTH_SOCK",
        "GIT_SSH_COMMAND",
        "MISTRAL_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "UV_PUBLISH_TOKEN",
        "UV_PUBLISH_PASSWORD",
        "UV_INDEX_INTERNAL_PASSWORD",
        "UV_INDEX_URL",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "GIT_PYTHON_GIT_EXECUTABLE",
        "CARGO_REGISTRIES_INTERNAL_TOKEN",
        "=C:",
        "",
    ] {
        assert!(!kept(name), "{name} must not reach the shared server");
    }
}

#[test]
fn what_the_server_needs_to_run_is_kept_in_any_case() {
    for name in [
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "HTTPS_PROXY",
        "https_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "MALLOC_ARENA_MAX",
        "UV_CACHE_DIR",
        "UV_PYTHON",
        "PYTHONUTF8",
        "PYTHON_KEYRING_BACKEND",
        "KEYRING_PROPERTY_KEYCHAIN",
        "RUST_LOG",
        "RUSTUP_TOOLCHAIN",
        "VIBE_HOME",
        "VIBE_ENABLE_TELEMETRY",
        "VIBE_SHARED_APP_SERVER_LOCK_WAIT_MS",
        "SystemRoot",
        "Path",
        "LOCALAPPDATA",
        "ProgramFiles(x86)",
    ] {
        assert!(kept(name), "{name} must reach the shared server");
    }
}

#[test]
fn allowed_keeps_the_values_of_the_kept_names_only() {
    let vars = [
        ("PATH", "/usr/bin"),
        ("GITHUB_TOKEN", "ghp_secret"),
        ("LC_ALL", "C"),
    ]
    .map(|(name, value)| (OsString::from(name), OsString::from(value)));
    let kept = allowed(vars);
    assert_eq!(
        kept.into_iter().collect::<Vec<_>>(),
        [("LC_ALL", "C"), ("PATH", "/usr/bin")]
            .map(|(name, value)| (OsString::from(name), OsString::from(value)))
    );
}

#[cfg(unix)]
#[test]
fn a_name_that_is_not_utf8_is_dropped() {
    use std::os::unix::ffi::OsStrExt;

    assert!(!is_allowed(OsStr::from_bytes(b"PATH\xff")));
}
