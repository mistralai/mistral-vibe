//! OSC 7 reports: the terminal learns the session folder, so new tabs open there.

use std::io::Write;

use percent_encoding::{utf8_percent_encode, AsciiSet, NON_ALPHANUMERIC};

use crate::app::App;

/// Kept as is in the URI: RFC 3986 unreserved bytes, `/` and a Windows drive's `:`.
const KEPT: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'-')
    .remove(b'.')
    .remove(b'_')
    .remove(b'~')
    .remove(b'/')
    .remove(b':');

/// The folder the terminal was told about, and the launch folder it gets back on exit.
#[derive(Default)]
pub struct TerminalCwd {
    enabled: bool,
    launch: Option<String>,
    reported: Option<String>,
    pending: Option<String>,
}

impl TerminalCwd {
    /// Report `cwd` at the next flush; `enabled` only when stdout is a terminal.
    pub fn start(&mut self, cwd: &str, launch: Option<String>, enabled: bool) {
        self.enabled = enabled;
        self.launch = launch;
        self.follow(cwd);
    }

    /// Queue `cwd`; back on the folder already written, drop the queued one.
    pub fn follow(&mut self, cwd: &str) {
        if self.enabled {
            self.pending = (self.reported.as_deref() != Some(cwd)).then(|| cwd.to_owned());
        }
    }

    pub fn take(&mut self) -> Option<String> {
        let cwd = self.pending.take()?;
        self.reported = Some(cwd.clone());
        Some(cwd)
    }

    /// The launch folder, unless it is still the one reported.
    pub fn take_shutdown(&mut self) -> Option<String> {
        let launch = self.launch.take().filter(|_| self.enabled)?;
        (self.reported.as_deref() != Some(launch.as_str())).then_some(launch)
    }
}

/// `ESC ] 7 ; file://host/path ST`, tmux-passthrough wrapped when `tmux`.
pub fn sequence(host: &str, path: &str, tmux: bool) -> String {
    let path = match cfg!(windows) {
        true => path.replace('\\', "/"),
        false => path.to_owned(),
    };
    let slash = if path.starts_with('/') { "" } else { "/" };
    let host = utf8_percent_encode(host, KEPT);
    let seq = format!(
        "\x1b]7;file://{host}{slash}{}\x1b\\",
        utf8_percent_encode(&path, KEPT)
    );
    match tmux {
        true => format!("\x1bPtmux;{}\x1b\\", seq.replace('\x1b', "\x1b\x1b")),
        false => seq,
    }
}

pub fn flush(app: &mut App) {
    if let Some(cwd) = app.terminal_cwd.take() {
        write(&cwd);
    }
}

pub fn shutdown(app: &mut App) {
    if let Some(cwd) = app.terminal_cwd.take_shutdown() {
        write(&cwd);
    }
}

fn write(cwd: &str) {
    let host = crate::shared_server::host_ids::host_name();
    let mut out = std::io::stdout();
    let _ = out.write_all(sequence(&host, cwd, crate::tmux::inside()).as_bytes());
    let _ = out.flush();
}
