//! Terminal-emulator detection.

/// App-server `TerminalEmulator` values, sent as `ClientInfo.terminalEmulator`.
pub const VSCODE: &str = "vscode";
pub const VSCODE_INSIDERS: &str = "vscode_insiders";
pub const CURSOR: &str = "cursor";
pub const JETBRAINS: &str = "jetbrains";
pub const APPLE_TERMINAL: &str = "apple_terminal";
pub const ITERM2: &str = "iterm2";
pub const WEZTERM: &str = "wezterm";
pub const GHOSTTY: &str = "ghostty";
pub const ALACRITTY: &str = "alacritty";
pub const KITTY: &str = "kitty";
pub const HYPER: &str = "hyper";
pub const WINDOWS_TERMINAL: &str = "windows_terminal";
pub const UNKNOWN: &str = "unknown";

/// The hosts the VS Code extension promo targets.
pub const VSCODE_FAMILY_TERMINALS: [&str; 3] = [VSCODE, VSCODE_INSIDERS, CURSOR];

/// Whether `terminal` is in `VSCODE_FAMILY_TERMINALS`.
pub fn is_vscode_family(terminal: &str) -> bool {
    VSCODE_FAMILY_TERMINALS.contains(&terminal)
}

/// Detect the host terminal; inside tmux, which sets `TERM_PROGRAM=tmux`, first from the attached terminal's XTVERSION reply.
pub fn detect() -> &'static str {
    detect_with(&Env, crate::tmux::client_termtype)
}

/// `detect` over any environment, asking `termtype` for the tmux client's XTVERSION reply only `in_tmux`.
pub fn detect_with(env: &dyn EnvSource, termtype: impl FnOnce() -> Option<String>) -> &'static str {
    in_tmux(env)
        .then(termtype)
        .flatten()
        .and_then(|reply| from_xtversion(&reply, env))
        .unwrap_or_else(|| detect_from(env))
}

/// The terminal an XTVERSION reply names, such as `iTerm2 3.7.7`; `xterm.js`, which Hyper and others also use, is VS Code only when its env says so.
pub fn from_xtversion(reply: &str, env: &dyn EnvSource) -> Option<&'static str> {
    let name = reply.split([' ', '(']).next()?.to_lowercase();
    match name.as_str() {
        "iterm2" => Some(ITERM2),
        "ghostty" => Some(GHOSTTY),
        "kitty" => Some(KITTY),
        "wezterm" => Some(WEZTERM),
        "alacritty" => Some(ALACRITTY),
        "xterm.js" if VSCODE_PATH_VARS.iter().any(|name| env.present(name)) => {
            Some(vscode_family(env, false))
        }
        _ => None,
    }
}

/// Cursor, VS Code Insiders or VS Code, from the install paths the `VSCODE_*` env carries or an `-insider` version.
fn vscode_family(env: &dyn EnvSource, insider_version: bool) -> &'static str {
    if paths_mention(env, "cursor") {
        CURSOR
    } else if insider_version || paths_mention(env, "insiders") {
        VSCODE_INSIDERS
    } else {
        VSCODE
    }
}

/// Whether the host terminal is Rex, which has no `TerminalEmulator` wire value.
pub fn is_rex() -> bool {
    Env.get("TERM_PROGRAM")
        .is_some_and(|term| term.eq_ignore_ascii_case("rex"))
}

/// `detect` over any environment source.
pub fn detect_from(env: &dyn EnvSource) -> &'static str {
    let term_program = env.get("TERM_PROGRAM").unwrap_or_default().to_lowercase();
    if term_program == "vscode" {
        let version = env.get("TERM_PROGRAM_VERSION").unwrap_or_default();
        return vscode_family(env, version.to_lowercase().ends_with("-insider"));
    }
    if let Some(terminal) = from_term_program(&term_program) {
        return terminal;
    }
    from_env_markers(env).unwrap_or(UNKNOWN)
}

/// `TERM_PROGRAM` values other than `vscode`.
pub fn from_term_program(term_program: &str) -> Option<&'static str> {
    match term_program {
        "apple_terminal" => Some(APPLE_TERMINAL),
        "iterm.app" => Some(ITERM2),
        "wezterm" => Some(WEZTERM),
        "ghostty" => Some(GHOSTTY),
        "alacritty" => Some(ALACRITTY),
        "kitty" => Some(KITTY),
        "hyper" => Some(HYPER),
        _ => None,
    }
}

/// Multiplexer and shell markers.
pub fn from_env_markers(env: &dyn EnvSource) -> Option<&'static str> {
    let markers = [
        ("WEZTERM_PANE", WEZTERM),
        ("GHOSTTY_RESOURCES_DIR", GHOSTTY),
        ("KITTY_WINDOW_ID", KITTY),
        ("ALACRITTY_SOCKET", ALACRITTY),
        ("ALACRITTY_LOG", ALACRITTY),
        ("WT_SESSION", WINDOWS_TERMINAL),
        ("WT_PROFILE_ID", WINDOWS_TERMINAL),
    ];
    for (name, terminal) in markers {
        if env.present(name) {
            return Some(terminal);
        }
    }
    if env
        .get("TERMINAL_EMULATOR")
        .is_some_and(|value| value.to_lowercase().contains("jetbrains"))
    {
        return Some(JETBRAINS);
    }
    None
}

/// Whether the process runs in a tmux pane: tmux 3.2+ sets `TERM_PROGRAM=tmux`, and a terminal started from a pane keeps `TMUX` but names itself.
pub fn in_tmux(env: &dyn EnvSource) -> bool {
    (env.get("TMUX").is_some() || env.get("TMUX_PANE").is_some())
        && env
            .get("TERM_PROGRAM")
            .is_some_and(|program| program.eq_ignore_ascii_case("tmux"))
}

/// The multiplexer the environment names (`tmux`, `screen` or `zellij`), an inherited `TMUX` included; for telemetry: gate behaviour on `in_tmux`.
pub fn multiplexer(env: &dyn EnvSource) -> Option<&'static str> {
    [("TMUX", "tmux"), ("STY", "screen"), ("ZELLIJ", "zellij")]
        .into_iter()
        .find_map(|(name, multiplexer)| env.present(name).then_some(multiplexer))
}

/// An SSH session, where the native clipboard is the remote host's.
pub fn is_ssh(env: &dyn EnvSource) -> bool {
    env.get("SSH_CONNECTION").is_some() || env.get("SSH_TTY").is_some()
}

/// A WSL shell, whose clipboard is the Windows host's.
pub fn is_wsl(env: &dyn EnvSource) -> bool {
    env.present("WSL_DISTRO_NAME") || env.present("WSL_INTEROP")
}

/// Env vars VS Code and its forks set to paths inside their install.
const VSCODE_PATH_VARS: [&str; 4] = [
    "VSCODE_GIT_ASKPASS_NODE",
    "VSCODE_GIT_ASKPASS_MAIN",
    "VSCODE_IPC_HOOK_CLI",
    "VSCODE_NLS_CONFIG",
];

/// Whether a `VSCODE_*` path mentions `needle`, such as `cursor` when Cursor hosts the terminal.
fn paths_mention(env: &dyn EnvSource, needle: &str) -> bool {
    VSCODE_PATH_VARS.iter().any(|name| {
        env.get(name)
            .unwrap_or_default()
            .to_lowercase()
            .contains(needle)
    })
}

pub trait EnvSource {
    fn get(&self, name: &str) -> Option<String>;
    fn present(&self, name: &str) -> bool {
        self.get(name).is_some_and(|value| !value.is_empty())
    }
}

/// The process environment.
pub struct Env;

impl EnvSource for Env {
    fn get(&self, name: &str) -> Option<String> {
        std::env::var(name).ok()
    }
}
