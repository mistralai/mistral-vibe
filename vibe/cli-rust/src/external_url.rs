//! Open external URLs without coupling the UI to a terminal feature.

use std::fs::OpenOptions;
use std::io::Write;
use std::process::{Command, Stdio};

const ACTION_LOG_ENV: &str = "VIBE_E2E_ACTION_LOG";
/// Editor URL schemes that open a local file, such as `vscode://file/...:12`.
pub const EDITOR_SCHEMES: [&str; 5] = ["vscode", "vscode-insiders", "cursor", "windsurf", "zed"];
const WEB_SCHEMES: [&str; 2] = ["http", "https"];

pub fn open(url: &str) {
    if !is_safe(url) {
        tracing::warn!(url, "refusing to open url");
        return;
    }
    open_checked(url);
}

pub fn open_file(url: &str) {
    let valid = !url.chars().any(char::is_control)
        && url::Url::parse(url)
            .ok()
            .filter(|parsed| parsed.scheme() == "file")
            .and_then(|parsed| parsed.to_file_path().ok())
            .is_some_and(|path| path.is_absolute());
    if !valid {
        tracing::warn!(url, "refusing to open attachment path");
        return;
    }
    open_checked(url);
}

fn open_checked(url: &str) {
    if record(url) {
        return;
    }
    if let Err(err) = open_system(url) {
        tracing::debug!(%err, url, "failed to open url");
    }
}

pub fn is_safe(url: &str) -> bool {
    (has_scheme(url, &WEB_SCHEMES) || has_scheme(url, &EDITOR_SCHEMES))
        && !url.chars().any(char::is_control)
}

fn has_scheme(url: &str, schemes: &[&str]) -> bool {
    url.split_once(':').is_some_and(|(scheme, _)| {
        schemes
            .iter()
            .any(|known| scheme.eq_ignore_ascii_case(known))
    })
}

fn record(url: &str) -> bool {
    let Some(path) = std::env::var_os(ACTION_LOG_ENV) else {
        return false;
    };
    let Ok(mut file) = OpenOptions::new().create(true).append(true).open(path) else {
        return true;
    };
    let action = serde_json::json!({"kind": "open_url", "url": url});
    let _ = serde_json::to_writer(&mut file, &action);
    let _ = writeln!(file);
    true
}

/// The TUI owns the terminal, so the opener never inherits its streams.
#[cfg(any(unix, target_os = "windows"))]
fn spawn_detached(mut command: Command) -> std::io::Result<()> {
    crate::child_env::strip_std_command(&mut command);
    command
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map(drop)
}

#[cfg(target_os = "macos")]
fn open_system(url: &str) -> std::io::Result<()> {
    let mut command = Command::new("open");
    command.arg(url);
    spawn_detached(command)
}

#[cfg(target_os = "windows")]
fn open_system(url: &str) -> std::io::Result<()> {
    let mut command = Command::new("rundll32.exe");
    command.args(["url.dll,FileProtocolHandler", url]);
    spawn_detached(command)
}

#[cfg(all(unix, not(target_os = "macos")))]
fn open_system(url: &str) -> std::io::Result<()> {
    if has_scheme(url, &WEB_SCHEMES) && open_with_browser_env(url) {
        return Ok(());
    }
    let mut command = Command::new("xdg-open");
    command.arg(url);
    spawn_detached(command)
}

/// `$BROWSER`: ':'-separated commands, `%s` is the URL (appended if absent); each runs detached so it never takes the terminal.
#[cfg(all(unix, not(target_os = "macos")))]
fn open_with_browser_env(url: &str) -> bool {
    let Ok(browsers) = std::env::var("BROWSER") else {
        return false;
    };
    browsers.split(':').any(|browser| {
        let mut has_url = false;
        let mut args: Vec<String> = browser
            .split_ascii_whitespace()
            .map(|arg| expand_browser_arg(arg, url, &mut has_url))
            .collect();
        if args.is_empty() {
            return false;
        }
        if !has_url {
            args.push(url.to_owned());
        }
        let mut command = Command::new(&args[0]);
        command.args(&args[1..]);
        spawn_detached(command).is_ok()
    })
}

/// Expands `%s` to the URL, `%c` to `:` and `%%` to `%` in one pass, so the URL is never expanded itself.
#[cfg(all(unix, not(target_os = "macos")))]
fn expand_browser_arg(arg: &str, url: &str, has_url: &mut bool) -> String {
    let mut expanded = String::with_capacity(arg.len());
    let mut chars = arg.chars();
    while let Some(ch) = chars.next() {
        match (ch, chars.clone().next()) {
            ('%', Some('s')) => {
                expanded.push_str(url);
                *has_url = true;
            }
            ('%', Some('c')) => expanded.push(':'),
            ('%', Some('%')) => expanded.push('%'),
            _ => {
                expanded.push(ch);
                continue;
            }
        }
        chars.next();
    }
    expanded
}

#[cfg(not(any(target_os = "macos", target_os = "windows", unix)))]
fn open_system(_url: &str) -> std::io::Result<()> {
    Ok(())
}
