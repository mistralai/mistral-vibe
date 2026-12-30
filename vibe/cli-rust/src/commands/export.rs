//! `/export [path]`: the whole conversation saved as a Markdown file.

mod markdown;

use std::fs::OpenOptions;
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::Value;

pub use markdown::markdown;

use super::submission::{new_message_id, NOTICE_TIMEOUT_SECS};
use crate::app::{App, Severity};
use crate::server::Client;
use crate::transcript::{local, Transcript};
use crate::utils::paths::user_home;

const NO_SESSION: &str = "No conversation to export yet.";
const NOT_A_PATH: &str = "`-` is not a file path: pass a file or folder to /export";
const UNEXPECTED_HISTORY: &str = "Could not read the conversation: unexpected response";
/// Far above a headless run's cap: users export their long sessions on purpose.
const MAX_ENTRIES: usize = 50_000;
/// How many default names a folder tries before asking for a path.
const MAX_COPIES: usize = 999;

/// Where the export landed, or why it failed.
pub struct Event(Result<PathBuf, String>);

pub(super) fn command(app: &mut App, client: &Arc<Client>, args: &str) {
    let Some(session_id) = app.session.session_id.clone() else {
        return local::add_command_error(&mut app.view.transcript, &new_message_id(), NO_SESSION);
    };
    let base = app.session.cwd.as_deref().map(PathBuf::from);
    let base = base
        .or_else(|| std::env::current_dir().ok())
        .unwrap_or_default();
    let Some(path) = target(args, &base, &user_home().unwrap_or_default()) else {
        return local::add_command_error(&mut app.view.transcript, &new_message_id(), NOT_A_PATH);
    };
    let title = app.terminal_notifier.session_title().map(str::to_owned);
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let history =
            crate::headless_history::read_history(&client, &session_id, MAX_ENTRIES).await;
        let history = match history {
            Ok(Value::Array(history)) => history,
            Ok(_) => return Event(Err(UNEXPECTED_HISTORY.to_owned())),
            Err(error) => return Event(Err(format!("Could not read the conversation: {error:#}"))),
        };
        // Off the UI thread: building a long transcript takes seconds.
        let written = crate::work::spawn_blocking(move || {
            let text = markdown(title.as_deref(), &Transcript::from_history(history));
            write_new(path, &session_id, &text)
        })
        .await;
        Event(written.unwrap_or_else(|error| Err(error.to_string())))
    });
}

pub fn apply_event(app: &mut App, Event(result): Event) {
    match result {
        Ok(path) => {
            let text = format!("Exported to {}", path.display());
            crate::ui::notice::show(app, Severity::Information, &text, NOTICE_TIMEOUT_SECS);
        }
        Err(error) => local::add_command_error(&mut app.view.transcript, &new_message_id(), &error),
    }
}

/// `vibe-session-<short id>.md`, then `-2`, `-3`… for later copies.
pub fn default_name(session_id: &str, copy: usize) -> String {
    let id = crate::sessions_page::short_id(session_id);
    match copy {
        1 => format!("vibe-session-{id}.md"),
        copy => format!("vibe-session-{id}-{copy}.md"),
    }
}

/// `args` relative to `base`, `~` for `home`; no path is `base` itself, and `-` is refused.
/// A trailing separator, which asks for a folder, is kept.
pub fn target(args: &str, base: &Path, home: &Path) -> Option<PathBuf> {
    if args.trim().is_empty() {
        return Some(base.to_path_buf());
    }
    let path = crate::cwd::resolve(args, base, home, None).ok()?;
    let folder = crate::paste_path::shell_path(args).ends_with(std::path::is_separator);
    Some(if folder { path.join("") } else { path })
}

/// Write `text` to the file `path`, or to the first free default name in the folder `path`; never overwrites.
pub fn write_new(path: PathBuf, session_id: &str, text: &str) -> Result<PathBuf, String> {
    let failed = |path: &Path, error: std::io::Error| match error.kind() {
        ErrorKind::AlreadyExists => format!(
            "{} already exists: pass another path to /export",
            path.display()
        ),
        _ => format!("Could not export to {}: {error}", path.display()),
    };
    let folder = path
        .as_os_str()
        .to_string_lossy()
        .ends_with(std::path::is_separator);
    if folder && !path.is_dir() {
        return Err(format!(
            "{} is not a folder: create it or pass another path to /export",
            path.display()
        ));
    }
    if !path.is_dir() {
        return create(&path, text)
            .map(|()| path.clone())
            .map_err(|error| failed(&path, error));
    }
    for copy in 1..=MAX_COPIES {
        let file = path.join(default_name(session_id, copy));
        match create(&file, text) {
            Err(error) if error.kind() == ErrorKind::AlreadyExists => continue,
            result => {
                return result
                    .map(|()| file.clone())
                    .map_err(|error| failed(&file, error))
            }
        }
    }
    Err(format!(
        "Too many exports in {}: pass a file path to /export",
        path.display()
    ))
}

/// A new file only its owner reads, holding `text`, removed again when the write fails.
fn create(path: &Path, text: &str) -> std::io::Result<()> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut file = options.open(path)?;
    file.write_all(text.as_bytes()).inspect_err(|_| {
        let _ = std::fs::remove_file(path);
    })
}
