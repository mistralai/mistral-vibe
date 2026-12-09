//! tmux queries: the clipboard's commands, the session's `mouse` option, its modified-key settings and the attached terminal.

use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Mutex};
use std::time::Duration;

pub mod focus;

/// Bound on the startup probe, which runs before the first frame.
const PROBE_TIMEOUT: Duration = Duration::from_secs(1);

/// Whether the containing tmux session had `mouse off` at the last `refresh`.
static MOUSE_OFF: AtomicBool = AtomicBool::new(false);
/// The attached terminal's `client_termtype` at the last `refresh`.
static CLIENT_TERMTYPE: Mutex<Option<String>> = Mutex::new(None);
/// The modified-key settings at the last `refresh`.
static KEYS: Mutex<Keys> = Mutex::new(Keys::UNKNOWN);

/// How tmux reports modified keys: `extended-keys`, the client's `termfeatures` and tmux's `version`; empty when unknown.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Keys {
    pub extended: String,
    pub features: String,
    pub version: String,
}

impl Keys {
    const UNKNOWN: Self = Self {
        extended: String::new(),
        features: String::new(),
        version: String::new(),
    };

    /// Whether tmux drops Vibe's OSC 8 links: 3.4+ passes them only to a client with the `hyperlinks` feature; false when unknown or older.
    pub fn drops_links(&self) -> bool {
        let mut parts = self.version.trim_start_matches("next-").split('.');
        // The leading digits only: tmux names releases like `3.5a` or `3.4-rc`.
        let mut part = || {
            let part = parts.next()?;
            let digits = part
                .find(|c: char| !c.is_ascii_digit())
                .unwrap_or(part.len());
            part[..digits].parse::<u32>().ok()
        };
        let version = (part().unwrap_or(0), part().unwrap_or(0));
        version >= (3, 4)
            && !self.features.is_empty()
            && !self.features.split(',').any(|f| f == "hyperlinks")
    }

    /// Whether tmux tells Shift+Enter from Enter to a pane that asks for modifyOtherKeys, in either `extended-keys-format` (the vendored crossterm decodes both).
    pub fn extended(&self) -> bool {
        matches!(self.extended.as_str(), "on" | "always")
    }

    /// The `~/.tmux.conf` lines Shift+Enter still needs; none when unknown, as before tmux 3.2.
    pub fn missing_config(&self) -> Vec<&'static str> {
        if self.extended.is_empty() {
            return Vec::new();
        }
        let mut lines = Vec::new();
        if self.extended == "off" {
            lines.push("set -s extended-keys on");
        }
        if !self.features.is_empty() && !self.features.split(',').any(|f| f == "extkeys") {
            lines.push("set -as terminal-features '*:extkeys'");
        }
        lines
    }
}

/// Stdout of `tmux <args>`; `None` when tmux is missing or fails.
pub fn run(args: &[&str]) -> Option<String> {
    let mut cmd = Command::new("tmux");
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    crate::child_env::strip_std_command(&mut cmd);
    let child = crate::job_control::spawn(&mut cmd);
    let output = child.ok()?.wait_with_output().ok()?;
    output
        .status
        .success()
        .then(|| String::from_utf8(output.stdout).ok())?
}

/// Re-read this pane's `mouse` option, `client_termtype` and modified-key settings, which mouse capture, Shift+Enter and terminal detection follow; outside tmux, or when tmux is slow or unreadable, the mouse stays on and the rest keeps its last value.
pub fn refresh() {
    let Some(output) = probe() else {
        MOUSE_OFF.store(false, Ordering::Relaxed);
        return;
    };
    let mut fields = output.lines().next().unwrap_or_default().split('\t');
    let off = matches!(fields.next().map(str::trim), Some("0" | "off"));
    MOUSE_OFF.store(off, Ordering::Relaxed);
    if let Ok(mut termtype) = CLIENT_TERMTYPE.lock() {
        *termtype = fields.next().map(str::to_owned);
    }
    let mut field = || fields.next().unwrap_or_default().trim().to_owned();
    let keys = Keys {
        extended: field(),
        features: field(),
        version: field(),
    };
    if let Ok(mut current) = KEYS.lock() {
        *current = keys;
    }
}

pub fn keys() -> Keys {
    KEYS.lock().map(|keys| keys.clone()).unwrap_or_default()
}

pub fn mouse_off() -> bool {
    MOUSE_OFF.load(Ordering::Relaxed)
}

/// The attached terminal's XTVERSION reply, such as `iTerm2 3.7.7`; empty when it sent none (Terminal.app), `None` outside tmux.
pub fn client_termtype() -> Option<String> {
    CLIENT_TERMTYPE.lock().ok()?.clone()
}

/// Whether this process runs in a tmux pane (`terminal_detect::in_tmux`).
pub fn inside() -> bool {
    crate::terminal_detect::in_tmux(&crate::terminal_detect::Env)
}

/// `display-message -p` for this pane, printing `format`.
pub fn display_args(format: &str) -> Vec<String> {
    let mut args = vec!["display-message".to_owned(), "-p".to_owned()];
    if let Ok(pane) = std::env::var("TMUX_PANE") {
        args.extend(["-t".to_owned(), pane]);
    }
    args.push(format.to_owned());
    args
}

fn probe() -> Option<String> {
    if !inside() {
        return None;
    }
    let args = display_args(
        "#{mouse}\t#{client_termtype}\t#{extended-keys}\t#{client_termfeatures}\t#{version}",
    );
    let (sender, receiver) = mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let args: Vec<&str> = args.iter().map(String::as_str).collect();
        let _ = sender.send(run(&args));
    });
    receiver.recv_timeout(PROBE_TIMEOUT).ok().flatten()
}
