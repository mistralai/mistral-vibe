//! Keyboard input handling for the prompt and completion popup.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use tokio::sync::mpsc;

use crate::app::{App, Status};
use crate::commands::{stress, submission};
use crate::config_write::Scope;
use crate::focus::Focus;
use crate::mouse::{scroll_chat, KEY_SCROLL_STEP};
use crate::quit_manager::QuitConfirmKey;
use crate::server::Client;
use crate::utils::input_edit;
use crate::{
    agents, chat_input, clipboard, completion_manager, composer_stash, composer_yank, config,
    config_write, connector_auth, debug_console, feedback, keymap, log_level_picker, mcp,
    mcp_oauth, message_queue, model_picker, paste_files, paste_image, paste_path, question_input,
    reverse_search, rewind, subagents, theme_picker, thinking_picker, turn_summary, voice,
};

fn is_ctrl_c(key: &KeyEvent) -> bool {
    // Ctrl+Shift+C is copy (handled below), so quit is Ctrl+C without shift.
    key.modifiers.contains(KeyModifiers::CONTROL)
        && !key.modifiers.contains(KeyModifiers::SHIFT)
        && key.code == KeyCode::Char('c')
}

/// Ctrl+R searches the prompt history.
fn is_ctrl_r(key: &KeyEvent) -> bool {
    key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('r')
}

/// Ctrl+T toggles voice recording.
fn is_ctrl_t(key: &KeyEvent) -> bool {
    key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('t')
}

fn is_ctrl_d(key: &KeyEvent) -> bool {
    key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('d')
}

/// Ctrl+\ toggles the debug console. A legacy terminal sends it as byte 0x1c,
/// which crossterm decodes as Ctrl+'4';
/// the Kitty protocol reports the backslash itself. The '4' arm is the only
/// reading of the legacy byte, but crossterm attaches no provenance to it, so
/// a real Ctrl+4 on a Kitty terminal toggles the console too (it has no other
/// binding).
fn is_ctrl_backslash(key: &KeyEvent) -> bool {
    if !key.modifiers.contains(KeyModifiers::CONTROL) {
        return false;
    }
    matches!(key.code, KeyCode::Char('\\') | KeyCode::Char('4'))
}

#[cfg(unix)]
pub fn request_suspend(app: &mut App, key: &KeyEvent) -> bool {
    let requested = key.modifiers.contains(KeyModifiers::CONTROL) && key.code == KeyCode::Char('z');
    app.suspend_requested |= requested;
    requested
}

#[cfg(not(unix))]
pub fn request_suspend(_: &mut App, _: &KeyEvent) -> bool {
    false
}

/// Copy: Ctrl+Y on Unix, Ctrl+Shift+C (either letter case) or Command+C everywhere.
pub(crate) fn is_copy_key(key: &KeyEvent) -> bool {
    let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
    let command = key.modifiers.contains(KeyModifiers::SUPER);
    let shift = key.modifiers.contains(KeyModifiers::SHIFT);
    (command && key.code == KeyCode::Char('c'))
        || composer_yank::is_yank_key(key)
        || (ctrl && shift && matches!(key.code, KeyCode::Char('c' | 'C')))
}

/// The cached text of an active mouse selection (region or bottom bar),
/// extracted at paint time. Empty selections yield `None`. The surfaces are
/// mutually exclusive, so at most one is set.
fn selection_text(app: &App) -> Option<String> {
    let region = app.selection.region.as_ref().map(|sel| sel.text.clone());
    let bottom_bar = app
        .selection
        .bottom_bar
        .as_ref()
        .map(|sel| sel.text.clone());
    region.or(bottom_bar).filter(|text| !text.is_empty())
}

/// Handle a copy binding without letting the active screen consume it.
pub(crate) fn handle_copy_key(app: &mut App, key: &KeyEvent) -> bool {
    if !is_copy_key(key) {
        return false;
    }
    app.chat_input.normalize_positions();
    if copy_selected_input(app) {
        return true;
    }
    if let Some(text) = selection_text(app) {
        // Region and bottom-bar text are cached at paint time so the copy
        // works regardless of the autocopy setting.
        clipboard::copy_to_clipboard(&text);
        let source = crate::code_preview::telemetry::note_copy(app);
        crate::telemetry::user_copied_text(app, &text, source);
        crate::ui::selection::flash(app);
        return true;
    }
    // A mouse selection whose text the next paint reads still owns the key.
    let mouse_selection = app.selection.region.is_some() || app.selection.bottom_bar.is_some();
    // With nothing selected, Ctrl+Y reaches the composer as a yank.
    !(composer_yank::is_yank_key(key) && composer_owns_key(app) && !mouse_selection)
}

/// Toggle the plan panel: Cmd+\, or the Alt+\ (ESC \) remap terminals deliver instead.
fn is_todo_key(key: &KeyEvent) -> bool {
    !key.modifiers.contains(KeyModifiers::CONTROL)
        && key
            .modifiers
            .intersects(KeyModifiers::SUPER | KeyModifiers::ALT)
        && key.code == KeyCode::Char('\\')
}

/// Ctrl+X moves from the prompt to the rail.
fn enters_rail(app: &App, key: &KeyEvent) -> bool {
    crate::rail::is_toggle_key(key) && composer_reachable(app)
}

/// Handle application-level bindings before a modal consumes local keys.
pub fn handle_priority_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) -> Option<bool> {
    // Where Tab moves through something, Shift+Tab moves back through it instead;
    // the Sessions page takes Shift+Tab itself.
    if key.code == KeyCode::BackTab
        && !crate::focus::tab_navigates(app)
        && app.focus() != Focus::SessionsPage
    {
        agents::cycle(app, client);
        return Some(false);
    }
    // The crash notice says "Press Ctrl+C to exit": nothing is left to copy, cancel or confirm.
    if is_ctrl_c(&key) && app.server_closed {
        return Some(true);
    }
    if is_ctrl_c(&key) && crate::proxy_setup::copy_selection(app, false) {
        return Some(false);
    }
    if is_ctrl_c(&key) {
        if app.recording_active() {
            app.cancel_recording();
            return Some(false);
        }
        if stress::stop(app) {
            return Some(false);
        }
        if composer_reachable(app) && reverse_search::cancel(app) {
            return Some(false);
        }
        // Queue selection takes Ctrl+C to remove the highlighted prompt (ADR 0013).
        if app.queue.selected.is_some() && !app.queue.editing && composer_reachable(app) {
            message_queue::handle_selection_key(app, client, key);
            return Some(false);
        }
        app.chat_input.normalize_positions();
        if composer_owns_key(app) && copy_selected_input(app) {
            return Some(false);
        }
        return Some(handle_ctrl_c(app, client));
    }
    // The search previews text Ctrl+D must not delete, nor quit over.
    if is_ctrl_d(&key) && app.reverse_search.is_some() && composer_reachable(app) {
        return Some(false);
    }
    if is_ctrl_d(&key) {
        return Some(handle_ctrl_d(app));
    }
    if handle_copy_key(app, &key) {
        return Some(false);
    }
    if is_ctrl_backslash(&key) {
        debug_console::toggle(app, client);
        return Some(false);
    }
    if crate::tmux_hint::handle_key(app, &key) {
        return Some(false);
    }
    if key.modifiers.contains(KeyModifiers::SHIFT) && app.focus() != Focus::SessionsPage {
        match key.code {
            KeyCode::Up => scroll_chat(app, true, KEY_SCROLL_STEP),
            KeyCode::Down => scroll_chat(app, false, KEY_SCROLL_STEP),
            _ => return None,
        }
        return Some(false);
    }
    None
}

fn copy_selected_input(app: &App) -> bool {
    let input = &app.chat_input;
    let Some((lo, hi)) = chat_input::selection_range(&input.input, input.cursor, input.anchor)
    else {
        return false;
    };
    // A collapsed paste copies as the text it stands for; pasted back, it collapses again.
    let text = input.mentions.expanded_range(&input.input, lo, hi);
    clipboard::copy_to_clipboard(&text);
    crate::telemetry::user_copied_text(app, &text, None);
    true
}

pub(crate) fn composer_owns_key(app: &App) -> bool {
    app.focus() == Focus::Composer && (app.queue.selected.is_none() || app.queue.editing)
}

/// Whether the composer and its queue mode receive keys before any modal or view.
pub(crate) fn composer_reachable(app: &App) -> bool {
    app.focus() == Focus::Composer && app.subagents.viewed_subagent_id.is_none()
}

/// Handle one key press; true means the application should exit.
pub fn handle_key(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    key: KeyEvent,
) -> bool {
    let before =
        if composer_owns_key(app) && !app.recording_active() && app.reverse_search.is_none() {
            crate::composer_history::before_key(app, &key)
        } else {
            app.chat_input.edit_history.checkpoint();
            None
        };
    let exit = handle_key_inner(app, client, config_tx, key);
    crate::composer_history::finish(&mut app.chat_input, before);
    exit
}

fn handle_key_inner(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    key: KeyEvent,
) -> bool {
    if let Some(exit) = handle_priority_key(app, client, key) {
        return exit;
    }
    let key = keymap::line_alias(key);
    if !matches!(key.code, KeyCode::Up | KeyCode::Down) || !key.modifiers.is_empty() {
        app.chat_input.vertical_column = None;
    }
    app.chat_input.normalize_positions();
    // The subagent list owns navigation and selection while focused; other
    // keys fall through, and the unfocused composer never edits.
    if app.subagents.list.focused {
        let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
        let plain = key.modifiers.is_empty();
        let list_key = matches!(
            key.code,
            KeyCode::Up
                | KeyCode::Down
                | KeyCode::Enter
                | KeyCode::Home
                | KeyCode::End
                | KeyCode::PageUp
                | KeyCode::PageDown
        ) || (plain && matches!(key.code, KeyCode::Char('j' | 'k')));
        match key.code {
            _ if list_key => {
                subagents::handle_list_key(app, key);
                return false;
            }
            // Esc on the list in main chat hands focus back with Main highlighted.
            KeyCode::Esc if app.subagents.viewed_subagent_id.is_none() => {
                subagents::leave_list(app);
                return false;
            }
            // App-level bindings still run while the list is focused.
            KeyCode::Esc => {}
            KeyCode::Char('o') if ctrl => {}
            _ => return false,
        }
    }
    // Reaching here the chat input owns the key.
    app.chat_input.last_keystroke = Some(crate::clock::now());
    if reverse_search::handle_key(app, &key) {
        return false;
    }
    // Ctrl+T toggles voice recording.
    if is_ctrl_t(&key) && app.voice.mode_enabled {
        app.toggle_recording();
        return false;
    }
    // While recording, Esc cancels and any other key stops it.
    if app.recording_active() {
        if key.code == KeyCode::Esc {
            app.cancel_recording();
        } else if app.voice.transcribe_state == voice::TranscribeState::Recording {
            app.stop_recording();
        }
        return false;
    }
    // The debug console never takes focus, so while it is visible the plain
    // navigation keys scroll its log instead of driving the composer (a
    // deliberate divergence); the queue selection
    // and editing modes and the completion popup still own them. A terminal
    // too narrow or too short for the dock hides the panel while it stays
    // open, and a hidden console must not take the keys.
    if app.debug_console.visible
        && app.queue.selected.is_none()
        && !completion_manager::is_open(app)
    {
        if let Some(intent) = debug_console::scroll_for_key(&key) {
            debug_console::scroll(app, client, intent);
            return false;
        }
    }
    if is_todo_key(&key) {
        app.todo_sidebar.open = !app.todo_sidebar.open;
        return false;
    }
    if app.feedback.message == feedback::Message::Prompt
        && !key
            .modifiers
            .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
    {
        match key.code {
            KeyCode::Char(rating @ '1'..='3') => {
                feedback::rate(app, client, rating.to_digit(10).unwrap_or_default() as u8);
                return false;
            }
            KeyCode::Char('0') => {
                feedback::snooze(app, client);
                return false;
            }
            KeyCode::Char(_) => feedback::hide(app),
            _ => {}
        }
    }
    if crate::goal::handle_prompt_key(app, client, &key) {
        return false;
    }
    // Queue selection locks the input: navigation, removal, edit and escape are
    // intercepted before any editing key (ADR 0013), only where its hints show.
    if app.queue.selected.is_some() && !app.queue.editing && composer_reachable(app) {
        message_queue::handle_selection_key(app, client, key);
        return false;
    }
    if is_ctrl_r(&key) && !app.queue.editing && !composer_hidden(app) {
        reverse_search::open(app);
        return false;
    }
    if composer_stash::is_stash_key(&key) && !app.queue.editing && !composer_hidden(app) {
        composer_stash::toggle(app);
        return false;
    }
    // Editing a queued prompt: only Escape is special, the rest edits the text.
    if app.queue.editing && key.code == KeyCode::Esc && composer_reachable(app) {
        message_queue::end_edit(app);
        return false;
    }
    if crate::external_editor::request(app, &key) {
        return false;
    }
    if composer_yank::is_yank_key(&key) {
        composer_yank::yank(app);
        return false;
    }
    if paste_image::is_paste_image_key(&key, paste_image::is_supported()) {
        paste_image::request(app, true, paste_image::pastes_text(&key));
        return false;
    }
    if app.chat_input.apply_mode_key(&key) {
        app.chat_input.scroll = None;
        crate::long_paste::dismiss(app);
        reset_history_state(app);
        completion_manager::input_changed(app);
        return false;
    }
    if enters_rail(app, &key) && crate::rail::enter(app) {
        return false;
    }
    // ChatInput editing (keymap -> Action -> apply), decoupled from the backend.
    // An edit resets history recall and the loaded-entry state and refreshes
    // completion; a caret/selection move only marks the caret as moved.
    if let Some(action) = keymap::action_for(&key) {
        app.chat_input.scroll = None;
        if matches!(action, chat_input::Action::Undo | chat_input::Action::Redo) {
            crate::long_paste::dismiss(app);
            crate::composer_history::restore(app, &action);
            return false;
        }
        let edit = action.is_edit();
        if edit {
            reset_history_state(app);
        }
        let from = app.chat_input.cursor;
        if edit {
            crate::long_paste::dismiss(app);
            // A line deletion starts at the start of the first line it takes.
            let line_start = matches!(action, chat_input::Action::DeleteLine).then(|| {
                let input = &app.chat_input;
                let first = input
                    .anchor
                    .map_or(input.cursor, |anchor| anchor.min(input.cursor));
                input_edit::line_bounds(&input.input, first).0
            });
            let removed = app
                .chat_input
                .edit_atomically(line_start, |input, cursor, anchor| {
                    chat_input::apply(&action, input, cursor, anchor);
                });
            if action.is_kill() && !removed.is_empty() {
                app.chat_input.kill_buffer = removed;
            }
            completion_manager::input_changed(app);
        } else {
            chat_input::apply(
                &action,
                &mut app.chat_input.input,
                &mut app.chat_input.cursor,
                &mut app.chat_input.anchor,
            );
            app.chat_input.snap_cursor(from);
            mark_cursor_moved(app);
            // Completion queries end at the caret, so a move re-filters the popup.
            completion_manager::refresh(app);
        }
        return false;
    }

    // App-level keys: Esc, scroll, completion/history nav, accept, submit.
    let shift = key.modifiers.contains(KeyModifiers::SHIFT);
    let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
    match key.code {
        // The subagent view is checked first.
        KeyCode::Esc if app.subagents.viewed_subagent_id.is_some() => {
            app.overlays.last_escape = None;
            subagents::show_main_chat(app, true);
        }
        KeyCode::Esc if completion_manager::dismiss(app) => app.overlays.last_escape = None,
        // The server is opening a session: it lands whatever is pressed, so Esc waits for it.
        KeyCode::Esc if crate::sessions_page::switching(app) => app.overlays.last_escape = None,
        KeyCode::Esc if app.session.shell_operation_id.is_some() => {
            crate::commands::shell::interrupt(app, client);
            app.overlays.last_escape = Some(crate::clock::now());
        }
        // Only a docked panel owns Esc; a dropped column must not swallow the interrupt.
        KeyCode::Esc if app.todo_sidebar.close() => {}
        // Escape while generating interrupts the turn.
        KeyCode::Esc if matches!(app.session.status, Status::Generating { .. }) => {
            submission::interrupt_turn(app, client);
            app.overlays.last_escape = Some(crate::clock::now());
        }
        // An active narrator stops without arming the double-escape.
        KeyCode::Esc if turn_summary::cancel(app) => {}
        KeyCode::Esc => handle_escape(app, client),
        // Ctrl+O toggles every tool group and result body.
        KeyCode::Char('o') if ctrl => app.toggle_tools(),
        KeyCode::Up if shift => scroll_chat(app, true, KEY_SCROLL_STEP),
        KeyCode::Down if shift => scroll_chat(app, false, KEY_SCROLL_STEP),
        KeyCode::Up if completion_manager::is_open(app) => completion_manager::navigate(app, false),
        KeyCode::Down if completion_manager::is_open(app) => {
            completion_manager::navigate(app, true)
        }
        KeyCode::PageUp if key.modifiers.is_empty() => move_cursor_page(app, false),
        KeyCode::PageDown if key.modifiers.is_empty() => move_cursor_page(app, true),
        // Up/Down move the caret within a multi-line chat input; at the top/bottom
        // they recall input history.
        KeyCode::Up => {
            app.chat_input.scroll = None;
            let (target, column, moved_row) = crate::ui::chat_input::vertical_move(app, false);
            app.chat_input.vertical_column = None;
            if !handle_history_up(app, !moved_row) {
                move_vertically(app, target, column);
            }
        }
        KeyCode::Down => {
            app.chat_input.scroll = None;
            let (target, column, moved_row) = crate::ui::chat_input::vertical_move(app, true);
            app.chat_input.vertical_column = None;
            if !handle_history_down(app, !moved_row) {
                if !moved_row {
                    app.set_app_focus(true);
                }
                move_vertically(app, target, column);
            }
        }
        KeyCode::Tab => completion_manager::tab(app),
        // A file (`@`) or skill (`/`) mention completion accepts on Enter without submitting.
        KeyCode::Enter
            if completion_manager::active_is_mention(app) && completion_manager::accept(app) => {}
        // A slash completion accepts the highlighted entry (completing e.g.
        // `/them` to `/theme`) and runs it in the same Enter. With no popup open,
        // accept is a no-op and the typed text is dispatched as-is.
        // An agent switch in flight swallows the submit.
        KeyCode::Enter if agents::switching(app) => {}
        KeyCode::Enter => {
            if completion_manager::accept_on_enter(app) {
                completion_manager::input_changed(app);
            }
            let typed = !app.chat_input.full_text().trim().is_empty();
            let exit = submission::submit(app, client, config_tx);
            // `submission` clears the input on submit but does not know about the
            // chat input caret; keep it in bounds so the next render is consistent.
            app.chat_input.cursor = app.chat_input.cursor.min(app.chat_input.input.len());
            app.chat_input.anchor = None;
            if typed && !exit {
                composer_stash::pop_after_submit(app);
            }
            return exit;
        }
        _ => {}
    }
    false
}

/// Escape with nothing to interrupt: a second one inside `DOUBLE_ESC_DELAY`
/// clears a non-empty input, else it enters rewind mode.
fn handle_escape(app: &mut App, client: &Arc<Client>) {
    let now = crate::clock::now();
    let doubled = rewind::is_double_escape(app.overlays.last_escape, now);
    app.overlays.last_escape = if doubled { None } else { Some(now) };
    if !doubled {
        return;
    }
    if app.chat_input.full_text().is_empty() {
        match submission::rewind_hint(app) {
            Some(hint) => crate::ui::notice::show_sticky(
                app,
                crate::app::Severity::Warning,
                &format!("Rewind is not available — {hint}"),
            ),
            None => rewind::start(app, client),
        }
        return;
    }
    reset_history_state(app);
    crate::composer_history::clear(app);
    completion_manager::input_changed(app);
}

/// Move the caret to an Up/Down `target`, keeping the `column` the next Up/Down aims at.
fn move_vertically(app: &mut App, target: usize, column: usize) {
    let from = app.chat_input.cursor;
    app.chat_input.cursor = target;
    app.chat_input.anchor = None;
    app.chat_input.snap_cursor(from);
    let chat = &mut app.chat_input;
    chat.vertical_column = Some(crate::app::VerticalColumn {
        cursor: chat.cursor,
        input_len: chat.input.len(),
        column,
    });
    mark_cursor_moved(app);
    completion_manager::refresh(app);
}

fn move_cursor_page(app: &mut App, down: bool) {
    app.chat_input.scroll = None;
    app.chat_input.anchor = None;
    let from = app.chat_input.cursor;
    app.chat_input.cursor = crate::ui::chat_input::page_cursor(app, down);
    app.chat_input.snap_cursor(from);
    mark_cursor_moved(app);
    completion_manager::refresh(app);
}

/// The `/theme` picker owns keys: arrows/jk preview, Enter selects, Esc reverts.
pub fn handle_theme_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => {
            theme_picker::cancel(app);
        }
        KeyCode::Up | KeyCode::Char('k') => theme_picker::navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => theme_picker::navigate(app, true),
        KeyCode::Enter => select_theme(app, client),
        _ => {}
    }
}

/// Commit the highlighted theme: apply it (a debounced preview may still be
/// pending), close the picker and persist it via `config/write`.
/// The written runtime comes back on the response; re-apply its theme so the UI
/// reflects the server's config exactly, as Python does.
pub(crate) fn select_theme(app: &mut App, client: &Arc<Client>) {
    let theme = theme_picker::selected_name(app).to_string();
    let Some(session_id) = app.session.session_id.clone() else {
        theme_picker::cancel(app);
        return;
    };
    theme_picker::preview(app);
    app.theme_picker.open = false;
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let ops = vec![config_write::set_op("/theme", theme)];
        let result =
            config_write::write(&client, &session_id, ops, "app-server config update").await;
        let applied = result
            .ok()
            .and_then(|result| crate::server::RuntimeSnapshot::config(&result)?.theme);
        match applied {
            Some(name) => theme_picker::Event::Applied(name),
            None => theme_picker::Event::Failed,
        }
    });
}

/// The log-level picker owns keys while open. Esc applies rather than cancels.
pub fn handle_log_level_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => log_level_picker::apply(app, client),
        KeyCode::Up | KeyCode::Char('k') => log_level_picker::navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => log_level_picker::navigate(app, true),
        KeyCode::Left | KeyCode::Char('h') => {
            log_level_picker::focus_badge(app, log_level_picker::BADGE_SESSION);
        }
        KeyCode::Right | KeyCode::Char('l') => {
            log_level_picker::focus_badge(app, log_level_picker::BADGE_CONFIG);
        }
        KeyCode::Enter => log_level_picker::toggle_badge(app),
        _ => {}
    }
}

pub fn handle_mcp_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    if mcp::search::handle_key(app, key) {
        return;
    }
    match key.code {
        // Esc backs out one level: the tool list to the source list, then closes.
        KeyCode::Esc if app.mcp.viewing_name.is_some() => mcp::back(app),
        KeyCode::Esc => mcp::close(app),
        KeyCode::Up | KeyCode::Char('k') => mcp::navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => mcp::navigate(app, true),
        KeyCode::Enter => mcp::select(app),
        KeyCode::Char('d') => mcp::set_disabled(app, client, true),
        KeyCode::Char('e') => mcp::set_disabled(app, client, false),
        KeyCode::Char('r') => mcp::refresh(app, client),
        _ => {}
    }
}

/// The connector auth app owns keys while open.
pub fn handle_connector_auth_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => connector_auth::close(app, client, false),
        KeyCode::Char('r') | KeyCode::Char('R') => connector_auth::refresh(app, client),
        KeyCode::Up | KeyCode::Char('k') => connector_auth::navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => connector_auth::navigate(app, true),
        KeyCode::Enter => connector_auth::select(app),
        _ => {}
    }
}

/// The MCP OAuth app owns keys while open.
pub fn handle_mcp_oauth_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => mcp_oauth::close(app, client),
        KeyCode::Char('r') | KeyCode::Char('R') => mcp_oauth::refresh(app, client),
        KeyCode::Up | KeyCode::Char('k') => mcp_oauth::navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => mcp_oauth::navigate(app, true),
        KeyCode::Enter => mcp_oauth::select(app),
        _ => {}
    }
}

/// The `/model` picker owns keys: `/` focuses the fuzzy search (typing filters),
/// arrows/jk navigate, Enter saves to config, `s` keeps the pick for this
/// session only, Esc leaves search, clears the filter, then cancels.
/// Unlike the theme picker, navigation does not live-preview.
pub fn handle_model_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    if model_picker::handle_search_key(app, &key) {
        return;
    }
    match key.code {
        KeyCode::Esc => model_picker::cancel(app),
        KeyCode::Up | KeyCode::Char('k') => model_picker::navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => model_picker::navigate(app, true),
        KeyCode::Enter => model_picker::select(app, client, Scope::Saved),
        KeyCode::Char('s') => model_picker::select(app, client, Scope::Session),
        _ => {}
    }
}

/// The `/thinking` picker owns keys: arrows/jk navigate, Enter commits to
/// `enter_scope`, `s` keeps the level for this session only, Esc cancels.
pub fn handle_thinking_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => thinking_picker::cancel(app),
        KeyCode::Up | KeyCode::Char('k') => thinking_picker::navigate(app, false),
        KeyCode::Down | KeyCode::Char('j') => thinking_picker::navigate(app, true),
        KeyCode::Enter => {
            let scope = thinking_picker::enter_scope(app);
            thinking_picker::select(app, client, scope);
        }
        KeyCode::Char('s') => thinking_picker::select(app, client, Scope::Session),
        _ => {}
    }
}

/// Hand a tracked task's answer to the main thread; dropped when there is no receiver.
pub(crate) async fn deliver<T>(tx: Option<mpsc::Sender<T>>, event: impl Into<T>) {
    if let Some(tx) = tx {
        let _ = tx.send(event.into()).await;
    }
}

/// Up-arrow: intercept for history when the caret is on the first visual row (or
/// still on a freshly loaded entry). Returns true when handled, false to let
/// the caller move the caret up a row instead.
fn handle_history_up(app: &mut App, on_first_row: bool) -> bool {
    let loaded_unmoved =
        app.chat_input.cursor_pos_after_load.is_some() && !app.chat_input.cursor_moved_since_load;
    let should_intercept = on_first_row || loaded_unmoved;
    if !should_intercept {
        return false;
    }
    // Freshly typed text: first Up parks the caret at the start (protecting the
    // draft); only from there does the next Up recall the previous entry.
    if !app.chat_input.input.is_empty() && app.chat_input.cursor != 0 && !loaded_unmoved {
        app.chat_input.cursor = 0;
        app.chat_input.anchor = None;
        mark_cursor_moved(app);
    } else if !message_queue::enter(app) {
        // Queued prompts take the recall Up before input history does.
        recall_previous(app);
    }
    true
}

/// Down-arrow: intercept for history only while on a loaded entry (unmoved, or on
/// the last visual row).
fn handle_history_down(app: &mut App, on_last_row: bool) -> bool {
    let on_loaded = app.chat_input.cursor_pos_after_load.is_some();
    let intercept = on_loaded && (!app.chat_input.cursor_moved_since_load || on_last_row);
    if !intercept {
        return false;
    }
    recall_next(app);
    true
}

fn recall_previous(app: &mut App) {
    let navigating = app.chat_input.history.is_navigating();
    let draft = app.chat_input.submitted_text();
    if let Some(entry) = app.chat_input.history.get_previous(&draft) {
        if !navigating {
            let snapshot = crate::edit_history::Snapshot::capture(&app.chat_input);
            app.chat_input.recall_draft = Some(snapshot);
        }
        load_history_entry(app, entry);
    }
}

fn recall_next(app: &mut App) {
    if let Some(entry) = app.chat_input.history.get_next() {
        let navigating = app.chat_input.history.is_navigating();
        // Leaving the recalled entries gives the draft back as it was; moving
        // within them keeps it for later.
        let draft = (!navigating)
            .then(|| app.chat_input.recall_draft.take())
            .flatten();
        match draft {
            Some(draft) => {
                draft.restore(&mut app.chat_input);
                park_after_load(app);
            }
            None => load_history_entry(app, entry),
        }
        if !navigating {
            app.chat_input.cursor_pos_after_load = None;
            app.chat_input.cursor_moved_since_load = false;
        }
    }
}

/// Load a recalled entry: place the caret at the end of its first line and record
/// the loaded-entry state.
fn load_history_entry(app: &mut App, entry: String) {
    crate::long_paste::load_collapsed(app, entry);
    park_after_load(app);
}

/// Park the caret at the end of the first line of text just loaded.
fn park_after_load(app: &mut App) {
    let col = app
        .chat_input
        .input
        .find('\n')
        .unwrap_or(app.chat_input.input.len());
    app.chat_input.cursor = col;
    app.chat_input.anchor = None;
    app.chat_input.cursor_pos_after_load = Some(col);
    app.chat_input.cursor_moved_since_load = false;
    completion_manager::reset_for_recall(app);
}

/// Mark the caret as moved off a loaded history entry so Up/Down edit text next.
pub(crate) fn mark_cursor_moved(app: &mut App) {
    if app.chat_input.cursor_pos_after_load.is_some()
        && !app.chat_input.cursor_moved_since_load
        && app.chat_input.cursor_pos_after_load != Some(app.chat_input.cursor)
    {
        app.chat_input.cursor_moved_since_load = true;
    }
}

/// Clear history navigation and the loaded-entry state after a text edit.
pub(crate) fn reset_history_state(app: &mut App) {
    app.chat_input.history.reset_navigation();
    app.chat_input.recall_draft = None;
    app.chat_input.cursor_pos_after_load = None;
    app.chat_input.cursor_moved_since_load = false;
}

/// Insert a bracketed paste at the cursor as one edit, normalizing CRs; a later
/// existence probe may turn a pasted path list into mentions as a second edit. A
/// paste replaces the active selection.
pub fn handle_paste(app: &mut App, text: String) {
    if composer_hidden(app) || reverse_search::paste(app, &text) {
        return;
    }
    let text = text.replace("\r\n", "\n").replace('\r', "\n");
    app.chat_input.normalize_positions();
    let before = crate::edit_history::Snapshot::capture(&app.chat_input);
    let probe = handle_paste_inner(app, &text);
    app.chat_input
        .record_edit(before, true, crate::clock::now());
    if let Some((start, raw, candidates)) = probe {
        paste_files::request_probe(app, start, raw, candidates);
    }
    if text.trim().is_empty() {
        paste_image::request(app, false, false);
    }
}

/// A rail window, the subagent list or a child view hides the composer, which then takes no paste.
pub(crate) fn composer_hidden(app: &App) -> bool {
    crate::rail::window_open(app)
}

/// Insert `text`; returns the inserted path list's start, text and paths when
/// only an existence probe can tell whether it becomes mentions.
fn handle_paste_inner(app: &mut App, text: &str) -> Option<(usize, String, Vec<String>)> {
    app.chat_input.normalize_positions();
    app.chat_input.scroll = None;
    reset_history_state(app);
    // Pasting a collapsed paste or image path again shows it as text instead of adding a copy.
    if crate::long_paste::expand(app, text) {
        completion_manager::input_changed(app);
        return None;
    }
    let names = app.chat_input.mode.names_images();
    // A `file://` URL or a WSL Windows path reads as its local path; undo restores the pasted text.
    let local = paste_path::local_image_paths(text, paste_image::is_wsl());
    let pasted = local.as_deref().unwrap_or(text);
    if let Some(paths) = paste_path::pasted_image_paths(pasted).filter(|_| names) {
        let span = paste_files::insert_images(app, &paths);
        crate::long_paste::offer_literal(app, text, span);
        completion_manager::input_changed(app);
        return None;
    }
    app.chat_input.widen_selection();
    if let Some((lo, hi)) = chat_input::selection_range(
        &app.chat_input.input,
        app.chat_input.cursor,
        app.chat_input.anchor,
    ) {
        app.chat_input.input.replace_range(lo..hi, "");
        app.chat_input.cursor = lo;
        app.chat_input.sync_mentions_at(lo);
    }
    app.chat_input.anchor = None;
    let text = app.chat_input.open_pasted_mode(text);
    // A path list stays inline: the existence probe turns it into compact mentions.
    // A `/cd` argument stays a path: `/cd` reads it, not the model.
    let cd_argument = crate::dir_completion::span(app, app.chat_input.cursor).is_some();
    let candidates = match app.chat_input.mode.names_images() && !cd_argument {
        true => paste_path::path_candidates(text),
        false => Vec::new(),
    };
    if candidates.is_empty() && crate::long_paste::is_long(text) {
        crate::long_paste::insert_collapsed(app, text);
        completion_manager::input_changed(app);
        return None;
    }
    let start = app.chat_input.cursor;
    input_edit::insert(&mut app.chat_input.input, &mut app.chat_input.cursor, text);
    app.chat_input.sync_mentions_at(start);
    completion_manager::input_changed(app);
    (!candidates.is_empty()).then(|| (start, text.to_owned(), candidates))
}

/// Ctrl+C ladder; returns true to exit.
fn handle_ctrl_c(app: &mut App, client: &Arc<Client>) -> bool {
    // A rail window hides the composer, so it closes before an unseen draft is cleared or a subagent view arms quit.
    if crate::rail::close_window(app) {
        return false;
    }
    if app.focus() == Focus::SessionsPage {
        crate::sessions_page::close(app, client);
        return false;
    }
    // The server is opening a session the page picked: it lands whatever is
    // pressed, so Ctrl+C neither cancels it nor arms quit meanwhile.
    if crate::sessions_page::switching(app) {
        return false;
    }
    if app.focus() == Focus::Loops {
        crate::loops::close(app);
        return false;
    }
    // The subagent view is checked before touching the input or the queue.
    if let Some(viewed) = app.subagents.viewed_subagent_id.clone() {
        if app.quit.is_confirmed(QuitConfirmKey::CtrlC) {
            return true;
        }
        // A read-only error message is appended instead of quitting.
        subagents::append_read_only_message(app, &viewed);
        request_quit_confirmation(app, QuitConfirmKey::CtrlC);
        return false;
    }
    if !app.chat_input.full_text().is_empty() {
        crate::composer_history::clear(app);
        reset_history_state(app);
        completion_manager::input_changed(app);
        app.quit.cancel_confirmation();
        return false;
    }
    if app.quit.is_confirmed(QuitConfirmKey::CtrlC) {
        return true;
    }
    // Reject the approval or cancel the question, which a turn shows over any picker.
    let esc = KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE);
    if app.approval.open {
        crate::approval::handle_key(app, client, esc);
        return false;
    }
    if app.question_app.open {
        question_input::handle_key(app, client, esc);
        return false;
    }
    // An active narrator stops first, before the queue step.
    if turn_summary::cancel(app) {
        return false;
    }
    // A picker hides the queue and the turn behind it, so never drop or interrupt them.
    if app.picker_focused() {
        request_quit_confirmation(app, QuitConfirmKey::CtrlC);
        return false;
    }
    // Ladder step before arming quit: drop the newest queued prompt (LIFO).
    if message_queue::pop_last(app, client) {
        return false;
    }
    // Running jobs the loading hint offers to interrupt.
    if app.session.shell_operation_id.is_some() {
        crate::commands::shell::interrupt(app, client);
        return false;
    }
    if matches!(app.session.status, Status::Generating { .. }) {
        submission::interrupt_turn(app, client);
        return false;
    }
    request_quit_confirmation(app, QuitConfirmKey::CtrlC);
    false
}

/// Ctrl+D; returns true to exit. Deletes right in the main-view input, else
/// quits (on a second press if confirmation is on).
fn handle_ctrl_d(app: &mut App) -> bool {
    let draft = !app.chat_input.full_text().is_empty();
    let viewing = app.subagents.viewed_subagent_id.is_some();
    // A rail window hides the draft: Ctrl+D neither edits it nor quits over it.
    if draft && !viewing && composer_hidden(app) {
        return false;
    }
    let editable = !viewing && app.reverse_search.is_none();
    if editable && draft {
        app.chat_input.normalize_positions();
        let before = crate::edit_history::Snapshot::capture(&app.chat_input);
        reset_history_state(app);
        crate::long_paste::dismiss(app);
        app.chat_input
            .edit_atomically(None, |input, cursor, anchor| {
                chat_input::apply(&chat_input::Action::DeleteRight, input, cursor, anchor);
            });
        app.chat_input
            .record_edit(before, false, crate::clock::now());
        completion_manager::input_changed(app);
        return false;
    }
    if !app.quit.ask_confirmation_on_exit || app.quit.is_confirmed(QuitConfirmKey::CtrlD) {
        return true;
    }
    request_quit_confirmation(app, QuitConfirmKey::CtrlD);
    false
}

fn request_quit_confirmation(app: &mut App, key: QuitConfirmKey) {
    let queued = app.queue.len();
    app.quit.request_confirmation(key, queued);
}
