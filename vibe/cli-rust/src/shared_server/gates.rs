//! Whether this launch may use the shared app server ("Who uses it" in the contract).

use crate::terminal_detect::EnvSource;

/// Set by the `vibe` launcher only when no app-server override reached it.
pub const BUILD_ENV: &str = "VIBE_APP_SERVER_BUILD";

/// Overrides that keep a private server even when the launcher was bypassed.
const OVERRIDES: [&str; 3] = [
    "VIBE_APP_SERVER_CMD",
    "VIBE_REPLAY_BIN",
    "VIBE_REPLAY_FIXTURE",
];

/// What the gates read, so they test without the process environment or a terminal.
pub struct GateInputs<'a> {
    pub env: &'a dyn EnvSource,
    pub requested: bool,
    pub stdin_tty: bool,
    pub stdout_tty: bool,
}

/// The build id to share under, or why this launch stays private (a debug log, never a line).
pub fn shared_build(inputs: &GateInputs) -> Result<String, &'static str> {
    if !inputs.requested {
        return Err("flag_off");
    }
    if !(inputs.stdin_tty && inputs.stdout_tty) {
        return Err("not_a_terminal");
    }
    let env = inputs.env;
    if env.get("CI").is_some() {
        return Err("ci");
    }
    if OVERRIDES.iter().any(|name| env.present(name)) {
        return Err("override");
    }
    if env.get("VIBE_EXTERNAL_HARNESS").as_deref() == Some("1") {
        return Err("external_harness");
    }
    env.get(BUILD_ENV)
        .map(|build| build.trim().to_owned())
        .filter(|build| !build.is_empty())
        .ok_or("no_build")
}

/// The gates over the process environment, the startup cache's flag and the real terminal.
/// `stdin_tty` is stdin as the launch got it: a piped prompt points stdin back at the
/// terminal once read (`headless_prompt`), and `echo hi | vibe` must still count as piped.
pub fn shared_build_from_process(stdin_tty: bool) -> Result<String, &'static str> {
    use std::io::IsTerminal;
    let env = crate::terminal_detect::Env;
    let requested = crate::utils::startup_cache::shared_app_server_requested(
        &env,
        crate::utils::startup_cache::SharedAppServerFlag::load_for(&env),
    );
    let build = shared_build(&GateInputs {
        env: &env,
        requested,
        stdin_tty,
        stdout_tty: std::io::stdout().is_terminal(),
    })?;
    refuse_elevated(process_is_elevated())?;
    Ok(build)
}

/// An elevated CLI never connects to a shared server (the contract's "Endpoint"): a server that
/// is not elevated would run its sessions, and an elevated one would run every other CLI's as
/// administrator. Elevation that cannot be read counts as elevated.
pub fn refuse_elevated(elevated: std::io::Result<bool>) -> Result<(), &'static str> {
    match elevated {
        Ok(false) => Ok(()),
        _ => Err("elevated"),
    }
}

#[cfg(windows)]
fn process_is_elevated() -> std::io::Result<bool> {
    super::win::token_is_elevated()
}

/// POSIX has no elevated token to refuse: root runs as its own uid, with its own key.
#[cfg(unix)]
fn process_is_elevated() -> std::io::Result<bool> {
    Ok(false)
}
