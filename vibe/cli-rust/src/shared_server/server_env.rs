//! The variables the shared server starts with: an allow-list, so no other variable of the
//! terminal that starts it (`GITHUB_TOKEN`, `KUBECONFIG`, `AWS_PROFILE`...) reaches a process
//! that serves every terminal. Sessions run with their own client's environment.
//!
//! A name belongs here only when the server reads it for itself, or its launch (`uv run` in a
//! source checkout, the Python it starts) or its own children need it; never for a session's
//! work. ADR 0023 states the rule; `tests/app_server/test_shared_server_env_sync.py` keeps the
//! Python side's own reads (proxy variables, logging) on this list.

use std::collections::BTreeMap;
use std::ffi::{OsStr, OsString};

/// Names kept, compared in any case.
const NAMES: &[&str] = &[
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "TZ",
    "TERM",
    "LANG",
    "LANGUAGE",
    "MALLOC_ARENA_MAX",
    // Linux keyring (Secret Service) and the browser a sign-in opens.
    "DBUS_SESSION_BUS_ADDRESS",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "BROWSER",
    // Proxy and TLS trust.
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    // The libraries of the Python the launch runs.
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
    // Read by the server for itself. Not `GIT_PYTHON_GIT_EXECUTABLE`: one terminal's git would
    // win for every session; each session reads its own client's value instead.
    "LOG_LEVEL",
    "LOG_MAX_BYTES",
    "DEBUG_MODE",
    "SENTRY_DSN",
    "AGENTS_HOME",
    // Logs and backtraces of the server's Rust harness core.
    "RUST_LOG",
    "RUST_BACKTRACE",
    // The keyring backend the server reads keys with (with `KEYRING_PROPERTY_*` below).
    "PYTHON_KEYRING_BACKEND",
    // How Python runs the server. Not `PYTHONPATH`, `PYTHONHOME` or `PYTHONSTARTUP`: a
    // project's own, which would load its code into the server.
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONPYCACHEPREFIX",
    // A source checkout's `uv run`, which may rebuild the native extension. No index URL,
    // token or password: uv reads those from its config files, and a URL may carry credentials.
    "UV_CACHE_DIR",
    "UV_CONFIG_FILE",
    "UV_NO_CONFIG",
    "UV_PROJECT_ENVIRONMENT",
    "UV_PYTHON",
    "UV_PYTHON_INSTALL_DIR",
    "UV_PYTHON_PREFERENCE",
    "UV_PYTHON_DOWNLOADS",
    "UV_NATIVE_TLS",
    "UV_OFFLINE",
    "UV_FROZEN",
    "UV_LOCKED",
    "UV_NO_SYNC",
    "UV_LINK_MODE",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
    // Windows.
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)",
    "COMMONPROGRAMW6432",
    "ALLUSERSPROFILE",
    "PUBLIC",
    "USERNAME",
    "USERDOMAIN",
    "HOMEDRIVE",
    "HOMEPATH",
    "COMPUTERNAME",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
];

/// Prefixes kept, compared in any case: locale, XDG folders, Vibe's own settings (a session
/// reads its own from its client), and the keyring backend's options.
const PREFIXES: &[&str] = &["LC_", "XDG_", "VIBE_", "KEYRING_PROPERTY_"];

/// Whether the shared server starts with the variable `name`.
pub fn is_allowed(name: &OsStr) -> bool {
    let Some(name) = name.to_str() else {
        return false;
    };
    NAMES.iter().any(|kept| name.eq_ignore_ascii_case(kept))
        || PREFIXES.iter().any(|prefix| {
            name.get(..prefix.len())
                .is_some_and(|head| head.eq_ignore_ascii_case(prefix))
        })
}

/// The allowed variables of `vars`.
pub fn allowed<I>(vars: I) -> BTreeMap<OsString, OsString>
where
    I: IntoIterator<Item = (OsString, OsString)>,
{
    vars.into_iter()
        .filter(|(name, _)| is_allowed(name))
        .collect()
}
