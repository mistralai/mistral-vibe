//! `/scratchpad` bottom app: the notes the agent saved in its scratchpad, read
//! from the app server (`session/scratchpad/read`) without a model call and
//! rendered by `ui::scratchpad`. The list opens a note in place; `o` opens a
//! read-only copy in the external editor.

use std::borrow::Cow;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde::Deserialize;
use serde_json::json;

use crate::app::App;
use crate::commands::CommandEvent;
use crate::input::deliver;
use crate::option_list::{MultiAction, OptionList};
use crate::server::request_error::{describe, unsupported};
use crate::server::{method, Client};
use crate::ui::visual_lines::Sc;
use crate::utils::scroll::ScrollPane;

/// Under a note the server cut at its size limit, in the panel and in the editor copy.
pub const CUT_NOTICE: &str = "The rest of this note is not shown: the view reached its size limit.";

/// Why an app server without `session/scratchpad/read` cannot show it.
const UNSUPPORTED_MESSAGE: &str = "This app server cannot show the scratchpad yet; update Vibe.";

/// A `session/scratchpad/read` answer.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Notes {
    #[serde(default)]
    pub files: Vec<Note>,
    /// Notes left out because the answer reached its size limit.
    #[serde(default)]
    pub omitted_files: usize,
}

#[derive(Clone, Debug, Deserialize)]
pub struct Note {
    pub path: String,
    #[serde(default)]
    pub content: String,
    /// The content stops before the end of the file.
    #[serde(default)]
    pub truncated: bool,
}

/// The open `/scratchpad` app.
#[derive(Default)]
pub struct State {
    pub open: bool,
    /// The last answer; `None` while the first read is in flight or failed.
    pub notes: Option<Notes>,
    /// Why the first read failed, shown in place of the list.
    pub error: Option<String>,
    /// Why the last refresh or editor handoff failed, shown above the hints.
    pub notice: Option<String>,
    pub list: OptionList<MultiAction>,
    /// Rows the list showed at its last draw, a PageUp/PageDown step.
    pub list_rows: usize,
    /// The note shown in place of the list, and its scroll.
    pub reader: Option<Reader>,
    /// Bumped on every read so a stale answer cannot overwrite a newer one.
    pub generation: u64,
    /// The read-only copies handed to the external editor, kept until Vibe exits or the session
    /// changes: an editor that returns at once (a GUI one without a wait flag) reads them later.
    pub copies: Vec<EditorCopy>,
}

/// The note shown in place of the list.
#[derive(Debug, Default)]
pub struct Reader {
    pub index: usize,
    pub pane: ScrollPane,
    /// The note's wrapped rows, kept until the note, the width or the notes change.
    pub(crate) wrapped: Option<Wrapped>,
}

impl Reader {
    fn new(index: usize) -> Self {
        Self {
            index,
            ..Self::default()
        }
    }
}

/// Note `index` wrapped at `width`, and two columns narrower once it needs a scrollbar.
#[derive(Debug)]
pub(crate) struct Wrapped {
    pub(crate) index: usize,
    pub(crate) width: u16,
    pub(crate) rows: Vec<Vec<Sc>>,
    pub(crate) narrow: Option<Vec<Vec<Sc>>>,
}

/// A note copied read-only to its own temporary directory for the external editor.
pub struct EditorCopy {
    pub file: PathBuf,
    _dir: tempfile::TempDir,
}

impl Drop for EditorCopy {
    /// Make the file writable so the directory removal that follows works on Windows too.
    fn drop(&mut self) {
        let _ = set_read_only(&self.file, false);
    }
}

/// A `session/scratchpad/read` answer.
pub enum Event {
    Read(Result<Notes, String>),
}

/// `/scratchpad`: open the app on the list and read the notes.
pub fn open(app: &mut App, client: &Arc<Client>) {
    app.scratchpad = State {
        open: true,
        generation: app.scratchpad.generation,
        copies: std::mem::take(&mut app.scratchpad.copies),
        ..State::default()
    };
    read(app, client);
}

/// `r`: read the notes again, keeping the highlighted or shown note.
pub fn refresh(app: &mut App, client: &Arc<Client>) {
    app.scratchpad.notice = None;
    read(app, client);
}

fn read(app: &mut App, client: &Arc<Client>) {
    // The main session's notes: a subagent's view is read-only and takes no command.
    let Some(session_id) = app.session.session_id.clone() else {
        app.scratchpad.error = Some("No active session.".to_owned());
        return;
    };
    let generation = app.scratchpad.generation.wrapping_add(1);
    app.scratchpad.generation = generation;
    let tx = app.command_tx.clone();
    let client = client.clone();
    crate::work::spawn(async move {
        let result = client
            .request(
                method::SESSION_SCRATCHPAD_READ,
                json!({"sessionId": session_id}),
            )
            .await
            .map_err(|error| match unsupported(&error) {
                true => UNSUPPORTED_MESSAGE.to_owned(),
                false => format!("Failed to read the scratchpad: {}", describe(&error)),
            })
            .and_then(|value| {
                serde_json::from_value(value)
                    .map_err(|error| format!("Failed to read the scratchpad: {error}"))
            });
        let event = CommandEvent::Scratchpad(Box::new((generation, Event::Read(result))));
        deliver(tx, event).await;
    });
}

/// Apply the server's answer; a stale generation is dropped. The highlighted
/// and the shown note stay on their path when it is still there.
pub fn apply_event(app: &mut App, generation: u64, event: Event) {
    let state = &mut app.scratchpad;
    if generation != state.generation {
        return;
    }
    let Event::Read(result) = event;
    let notes = match result {
        Ok(notes) => notes,
        // A failed refresh keeps the notes already shown.
        Err(error) if state.notes.is_some() => return state.notice = Some(error),
        Err(error) => return state.error = Some(error),
    };
    let path_at = |index: usize| {
        let files = state.notes.as_ref().map(|notes| notes.files.as_slice());
        files
            .and_then(|files| files.get(index))
            .map(|note| note.path.clone())
    };
    let highlighted = path_at(state.list.selected());
    let shown = state
        .reader
        .as_ref()
        .and_then(|reader| path_at(reader.index));
    let index_of = |path: &Option<String>| {
        let path = path.as_deref()?;
        notes.files.iter().position(|note| note.path == path)
    };
    let last = notes.files.len().saturating_sub(1);
    let selected = index_of(&highlighted).unwrap_or(state.list.selected().min(last));
    state.list.select(selected);
    match (index_of(&shown), state.reader.as_mut()) {
        (Some(index), Some(reader)) => {
            reader.index = index;
            reader.wrapped = None;
        }
        _ => state.reader = None,
    }
    state.error = None;
    state.notes = Some(notes);
}

/// The notes the last answer holds.
pub fn files(app: &App) -> &[Note] {
    app.scratchpad
        .notes
        .as_ref()
        .map_or(&[], |notes| notes.files.as_slice())
}

/// The highlighted note, or the shown one.
pub fn current(app: &App) -> Option<&Note> {
    let index = match &app.scratchpad.reader {
        Some(reader) => reader.index,
        None => app.scratchpad.list.selected(),
    };
    files(app).get(index)
}

/// Move the highlight one row, wrapping at the ends.
pub fn navigate(app: &mut App, down: bool) {
    let count = files(app).len();
    app.scratchpad.list.step(down, count, true, |_| true);
}

/// Enter: show the highlighted note in place of the list.
pub fn show(app: &mut App) {
    let index = app.scratchpad.list.selected();
    if index < files(app).len() {
        app.scratchpad.notice = None;
        app.scratchpad.reader = Some(Reader::new(index));
    }
}

/// The app owns the keyboard while open.
pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    if key
        .modifiers
        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
    {
        return;
    }
    if app.scratchpad.reader.is_some() {
        return reader_key(app, client, key);
    }
    let count = files(app).len();
    let page = app.scratchpad.list_rows.max(1);
    match key.code {
        KeyCode::Esc => close(app),
        KeyCode::Up | KeyCode::Char('k') => navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => navigate(app, true),
        KeyCode::PageUp | KeyCode::PageDown => {
            let down = key.code == KeyCode::PageDown;
            app.scratchpad.list.page(down, count, page);
        }
        KeyCode::Home => app.scratchpad.list.page(false, count, usize::MAX),
        KeyCode::End => app.scratchpad.list.page(true, count, usize::MAX),
        KeyCode::Enter => show(app),
        KeyCode::Char('o') => open_in_editor(app),
        KeyCode::Char('r') => refresh(app, client),
        _ => {}
    }
}

fn reader_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => {
            app.scratchpad.notice = None;
            app.scratchpad.reader = None;
            return;
        }
        KeyCode::Char('o') => return open_in_editor(app),
        KeyCode::Char('r') => return refresh(app, client),
        _ => {}
    }
    let Some(reader) = app.scratchpad.reader.as_mut() else {
        return;
    };
    let pane = &mut reader.pane;
    match key.code {
        KeyCode::Up | KeyCode::Char('k') => pane.scroll_by(false, 1),
        KeyCode::Down | KeyCode::Char('j') => pane.scroll_by(true, 1),
        KeyCode::PageUp => pane.page(false),
        KeyCode::PageDown => pane.page(true),
        KeyCode::Home => pane.scroll_to(0),
        KeyCode::End => pane.scroll_to(usize::MAX),
        _ => {}
    }
}

/// `o`: copy the note to a read-only temporary file and open it in the
/// external editor; nothing it saves reaches the scratchpad.
pub fn open_in_editor(app: &mut App) {
    let Some(note) = current(app) else {
        return;
    };
    match editor_copy(note) {
        Ok(copy) => {
            app.scratchpad.notice = None;
            app.external_editor_file = Some(copy.file.clone());
            // Kept past the editor's exit: one that hands the file to a running window returns at once.
            app.scratchpad.copies.push(copy);
        }
        Err(error) => {
            app.scratchpad.notice =
                Some(format!("Could not copy the note for the editor: {error}"));
        }
    }
}

/// The note's content in a new temporary directory, under its own file name so
/// the editor picks its file type, and read-only.
fn editor_copy(note: &Note) -> std::io::Result<EditorCopy> {
    let dir = tempfile::Builder::new()
        .prefix("vibe-scratchpad-")
        .tempdir()?;
    let name = Path::new(&note.path)
        .file_name()
        .map_or_else(|| "note".into(), |name| name.to_owned());
    let file = dir.path().join(name);
    std::fs::write(&file, copy_text(note).as_bytes())?;
    set_read_only(&file, true)?;
    Ok(EditorCopy { file, _dir: dir })
}

/// The note as its editor copy holds it: a cut note ends with the notice the panel shows, so it
/// does not read as complete.
fn copy_text(note: &Note) -> Cow<'_, str> {
    if !note.truncated {
        return Cow::Borrowed(&note.content);
    }
    let content = note.content.trim_end_matches('\n');
    Cow::Owned(format!("{content}\n\n{CUT_NOTICE}\n"))
}

#[cfg(unix)]
fn set_read_only(file: &Path, read_only: bool) -> std::io::Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let mode = if read_only { 0o444 } else { 0o644 };
    std::fs::set_permissions(file, std::fs::Permissions::from_mode(mode))
}

#[cfg(not(unix))]
fn set_read_only(file: &Path, read_only: bool) -> std::io::Result<()> {
    let mut permissions = std::fs::metadata(file)?.permissions();
    permissions.set_readonly(read_only);
    std::fs::set_permissions(file, permissions)
}

/// The session changed: close the app and remove the old session's editor copies.
pub fn session_changed(app: &mut App) {
    close(app);
    app.scratchpad.copies.clear();
}

/// Close the app; the editor copies stay until Vibe exits or the session changes.
pub fn close(app: &mut App) {
    app.scratchpad.open = false;
    app.scratchpad.reader = None;
    app.scratchpad.notice = None;
}
