//! The Windows clipboard through one PowerShell run, natively or from WSL.

use std::process::Command;
use std::time::Duration;

use super::parse::{powershell_clip, Clip};
use super::powershell::encoded_script;
use super::process::{capture, Ran};

/// PowerShell can take seconds to start, more so through WSL interop.
const POWERSHELL_TIMEOUT: Duration = Duration::from_secs(10);

/// The clipboard, or `None` when no PowerShell can be started.
pub fn read(text: bool, wsl: bool) -> Option<Clip> {
    let encoded = encoded_script(text);
    for program in programs(wsl) {
        let mut command = Command::new(program);
        command.args([
            "-NoProfile",
            "-NonInteractive",
            "-STA",
            "-EncodedCommand",
            &encoded,
        ]);
        match capture(&mut command, POWERSHELL_TIMEOUT) {
            Ran::Missing => continue,
            Ran::Failed => return Some(Clip::Failed),
            Ran::Output(output) => return Some(powershell_clip(&output, wsl)),
        }
    }
    None
}

fn programs(wsl: bool) -> &'static [&'static str] {
    match wsl {
        true => &[
            "powershell.exe",
            "pwsh.exe",
            "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
        ],
        false => &["powershell.exe", "pwsh.exe"],
    }
}
