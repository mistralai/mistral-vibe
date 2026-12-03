//! Clipboard-image paste on macOS, Linux, Windows and WSL, and composer token insertion.

use std::path::PathBuf;
use std::time::Duration;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use crate::app::{App, Severity, Status};
use crate::ui::notice;
use crate::{chat_input, paste_files, paste_path};

mod clipboard;
#[cfg(all(unix, not(target_os = "macos")))]
mod linux;
#[cfg(target_os = "macos")]
mod macos;
mod parse;
mod powershell;
mod process;
mod store;
#[cfg(not(target_os = "macos"))]
mod windows;

pub use clipboard::{is_wsl, linux_contents, linux_tool, read_clipboard, LinuxContent, LinuxTool};
pub use parse::{file_url_path, powershell_clip, uri_list, wsl_path, Clip};
pub use powershell::encoded_script;
pub use store::{clipboard_image_path, write_clipboard_image};

pub const PNG_MAGIC: &[u8] = b"\x89PNG\r\n\x1a\n";
/// Providers refuse a base64-encoded image over 10 MiB, and base64 grows it by 4/3.
pub const MAX_ENCODED_IMAGE_BYTES: usize = 10 * 1024 * 1024;
pub const MAX_IMAGE_BYTES: usize = MAX_ENCODED_IMAGE_BYTES / 4 * 3;
pub const MAX_IN_FLIGHT: usize = 8;
#[cfg(unix)]
const READ_TIMEOUT: Duration = Duration::from_secs(5);
const READ_FAILED: &str = "Could not read the clipboard. Try again.";
const NO_TOOL: &str = "Install wl-clipboard (Wayland) or xclip (X11) to paste clipboard images.";

#[derive(Default)]
pub struct State {
    pub in_flight: usize,
}

impl State {
    pub fn has_slot(&self) -> bool {
        self.in_flight < MAX_IN_FLIGHT
    }
}

pub enum Event {
    Empty {
        notify: bool,
    },
    TooLarge(usize),
    Failed,
    NoTool {
        notify: bool,
    },
    /// The clipboard tool failed, e.g. while another app held the clipboard.
    ReadFailed {
        notify: bool,
    },
    Pasted {
        path: PathBuf,
    },
    /// The clipboard text, pasted when the key also pastes text and no image was found.
    Text(String),
    ImageFiles(Vec<PathBuf>),
    Probed {
        start: usize,
        raw: String,
        paths: Option<Vec<String>>,
    },
}

pub fn is_supported() -> bool {
    cfg!(any(
        target_os = "macos",
        windows,
        target_os = "linux",
        target_os = "freebsd"
    ))
}

/// Ctrl+V, Alt+V or Ctrl+Alt+V, for terminals that keep Ctrl+V for their own paste; on Windows also Shift+Insert.
pub fn is_paste_image_key(key: &KeyEvent, supported: bool) -> bool {
    let v = key.code == KeyCode::Char('v')
        && [
            KeyModifiers::CONTROL,
            KeyModifiers::ALT,
            KeyModifiers::CONTROL | KeyModifiers::ALT,
        ]
        .contains(&key.modifiers);
    supported && (v || (cfg!(windows) && is_shift_insert(key)))
}

/// Whether the key pastes the clipboard text when it holds no image.
pub fn pastes_text(key: &KeyEvent) -> bool {
    let env = crate::terminal_detect::Env;
    let local_linux = cfg!(all(unix, not(target_os = "macos")))
        && !crate::terminal_detect::is_ssh(&env)
        && !is_wsl();
    pastes_text_on(key, cfg!(windows), local_linux)
}

/// Plain Ctrl+V reaches the app instead of the terminal's paste on Windows and on a local Linux desktop.
pub fn pastes_text_on(key: &KeyEvent, windows: bool, local_linux: bool) -> bool {
    let ctrl_v = key.code == KeyCode::Char('v') && key.modifiers == KeyModifiers::CONTROL;
    (ctrl_v && (windows || local_linux)) || (windows && is_shift_insert(key))
}

fn is_shift_insert(key: &KeyEvent) -> bool {
    key.code == KeyCode::Insert && key.modifiers == KeyModifiers::SHIFT
}

pub fn request(app: &mut App, notify_when_empty: bool, text: bool) {
    if is_supported() {
        paste_files::spawn_job(
            app,
            move || read_and_store(notify_when_empty, text),
            Event::Failed,
        );
    }
}

pub fn apply_event(app: &mut App, event: Event) {
    app.paste_image.in_flight = app.paste_image.in_flight.saturating_sub(1);
    match event {
        Event::Empty { notify: false } => {}
        Event::Empty { notify: true } => {
            notice::show_sticky(app, Severity::Warning, "No image found on the clipboard.");
        }
        Event::TooLarge(size) => notice::show_sticky(
            app,
            Severity::Warning,
            &format!(
                "Clipboard image is {}; max is {}.",
                natural_size(size),
                natural_size(MAX_IMAGE_BYTES)
            ),
        ),
        Event::Failed => {
            crate::notices::inline(app, Severity::Error, "Failed to save pasted image to disk.")
        }
        Event::NoTool { notify: false } => {}
        Event::NoTool { notify: true } => notice::show_sticky(app, Severity::Warning, NO_TOOL),
        Event::ReadFailed { notify: false } => {}
        Event::ReadFailed { notify: true } => {
            notice::show_sticky(app, Severity::Warning, READ_FAILED)
        }
        Event::Pasted { path } => paste_files::apply_image_files(app, vec![path]),
        Event::Text(text) => crate::input::handle_paste(app, text),
        Event::ImageFiles(paths) => paste_files::apply_image_files(app, paths),
        Event::Probed { start, raw, paths } => paste_files::apply_probed(app, start, &raw, paths),
    }
    if !app.chat_input.input.is_empty() {
        app.user_hints.dismiss_active();
    }
}

/// Warn and return true when the active model cannot take images.
pub(crate) fn rejects_images(app: &mut App) -> bool {
    if app.session.startup_config.images_supported || matches!(app.session.status, Status::Starting)
    {
        return false;
    }
    let name = &app.session.startup_config.active_model_display_name;
    let message = format!(
        "Model `{name}` does not support images. Switch with /model or ask me to enable image support for this model."
    );
    notice::show_sticky(app, Severity::Warning, &message);
    true
}

fn read_and_store(notify: bool, text: bool) -> Event {
    clip_event(read_clipboard(text), notify, text)
}

/// The event for what the clipboard held; copied files without an image paste as their paths when `text` is set.
pub fn clip_event(clip: Clip, notify: bool, text: bool) -> Event {
    let data = match clip {
        Clip::Files(files) => {
            let images = paste_files::image_files(files.clone());
            return match (images.is_empty(), text) {
                (false, _) => Event::ImageFiles(images),
                (true, true) => Event::Text(paths_text(&files)),
                (true, false) => Event::Empty { notify },
            };
        }
        Clip::Text(text) if !text.trim().is_empty() => return Event::Text(text),
        Clip::NoTool => return Event::NoTool { notify },
        Clip::Failed => return Event::ReadFailed { notify },
        Clip::Text(_) | Clip::Empty => return Event::Empty { notify },
        Clip::Image(data) => data,
    };
    if data.len() > MAX_IMAGE_BYTES {
        return Event::TooLarge(data.len());
    }
    match write_clipboard_image(&data) {
        Ok(path) => Event::Pasted { path },
        Err(error) => {
            tracing::warn!(%error, "failed to write pasted clipboard image");
            Event::Failed
        }
    }
}

fn paths_text(files: &[PathBuf]) -> String {
    let paths: Vec<_> = files.iter().map(|path| path.to_string_lossy()).collect();
    paths.join("\n")
}

/// Insert an image token at the caret, spaced from its neighbours, and return its byte span.
pub fn insert_image_token(
    input: &mut String,
    cursor: &mut usize,
    anchor: &mut Option<usize>,
    token: &str,
) -> (usize, usize) {
    if let Some((lo, hi)) = chat_input::selection_range(input, *cursor, *anchor) {
        input.replace_range(lo..hi, "");
        *cursor = lo;
    }
    *anchor = None;
    let insertion = paste_path::with_image_mention_boundaries(input, *cursor, token);
    let start = *cursor + insertion.find(token).unwrap_or_default();
    crate::utils::input_edit::insert(input, cursor, &insertion);
    (start, start + token.len())
}

fn natural_size(bytes: usize) -> String {
    if bytes < 1024 {
        return format!("{bytes} Bytes");
    }
    let mut value = bytes as f64;
    let mut unit = "Bytes";
    for next in ["KiB", "MiB", "GiB"] {
        value /= 1024.0;
        unit = next;
        if value < 1024.0 {
            break;
        }
    }
    format!("{value:.1} {unit}")
}
