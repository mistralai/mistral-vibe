//! Keys of the tasks, PR, goal or plan window, its text scroll, and closing whichever window is open.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent};

use super::{enter, is_toggle_key, open_item, open_recorded, painted, window, Item};
use crate::app::App;
use crate::focus::Focus;
use crate::server::Client;

/// The text window's first row: a row, the in-progress todo's, or the last page's, following new output.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Scroll {
    Row(usize),
    Current,
    End,
}

impl Default for Scroll {
    fn default() -> Self {
        Scroll::Row(0)
    }
}

/// ←→ in an open window: open the previous or next status item's window, wrapping at both ends.
pub fn switch(app: &mut App, client: &Arc<Client>, right: bool) {
    let mut items = painted(app);
    items.retain(|&item| item != Item::Search);
    if items.is_empty() {
        return;
    }
    // A window whose item the rail had no room for steps onto the painted ends.
    let next = match open_item(app).and_then(|item| items.iter().position(|i| *i == item)) {
        Some(current) if right => (current + 1) % items.len(),
        Some(current) => (current + items.len() - 1) % items.len(),
        None if right => 0,
        None => items.len() - 1,
    };
    open_recorded(app, client, items[next], "navigation");
}

/// Open the goal or plan window at `scroll`.
pub(super) fn show_text(app: &mut App, item: Item, scroll: Scroll) {
    app.rail.window = Some(item);
    app.rail.scroll = scroll;
}

/// Keys of the open tasks, PR, goal, plan or search window; an Esc the window leaves closes it back to the rail.
pub fn handle_window_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    if window(app) == Some(Item::Tasks) && crate::tasks_panel::handle_key(app, client, key) {
        return;
    }
    if window(app) == Some(Item::Search) && crate::transcript_search::handle_key(app, key) {
        return;
    }
    if key.code == KeyCode::Esc {
        close_text(app);
        return;
    }
    match window(app) {
        Some(Item::Prs) => crate::artifacts_modal::handle_key(app, key),
        Some(Item::Goal | Item::Plan) if key.modifiers.is_empty() && scroll_key(app, key.code) => {}
        Some(Item::Goal) => crate::goal::window_key(app, client, &key),
        _ => {}
    }
}

/// ↑↓/jk scroll the goal or plan text one row, clamped to what the last frame could show.
fn scroll_key(app: &mut App, code: KeyCode) -> bool {
    let down = match code {
        KeyCode::Up | KeyCode::Char('k') => false,
        KeyCode::Down | KeyCode::Char('j') => true,
        _ => return false,
    };
    scroll(app, down, 1);
    true
}

/// Move the goal, plan or output text by `rows`, dropping a selection over it; reaching the end follows new output again.
pub fn scroll(app: &mut App, down: bool, rows: usize) {
    let rail = &mut app.rail;
    // The in-progress todo's row and the last page's are known once a frame placed them.
    let before = match rail.scroll {
        Scroll::Row(row) => row.min(rail.scroll_max),
        Scroll::Current | Scroll::End => rail.scroll_top,
    };
    let top = match down {
        true => before.saturating_add(rows).min(rail.scroll_max),
        false => before.saturating_sub(rows),
    };
    // A key that moves nothing keeps following the output or the current todo.
    if top == before {
        return;
    }
    rail.scroll = match down && top == rail.scroll_max {
        true => Scroll::End,
        false => Scroll::Row(top),
    };
    moved(app);
}

/// Scroll by `rows`, as a selection drag past an edge does; returns the rows the text moved.
pub fn scroll_by(app: &mut App, rows: i32) -> i32 {
    let before = app.rail.scroll_top as i32;
    let after = (before + rows).clamp(0, app.rail.scroll_max as i32);
    scroll_to(app, after as usize);
    after - before
}

/// A screen-anchored selection must not stay over moved text; a document-anchored one rides it.
fn moved(app: &mut App) {
    let region = app.view.rail_window_selection_region;
    if region.scroll_target != crate::selection::ScrollTarget::Output {
        crate::selection::clear_region(app, crate::selection::RegionId::RailWindow);
    }
}

/// Put the goal, plan or output text's first row at `top`, as a scrollbar drag does; the last row follows new output again.
pub fn scroll_to(app: &mut App, top: usize) {
    let before = app.rail.scroll_top;
    app.rail.scroll = match top >= app.rail.scroll_max {
        true => Scroll::End,
        false => Scroll::Row(top),
    };
    if top != before {
        moved(app);
    }
}

fn close_text(app: &mut App) {
    if app.rail.window == Some(Item::Search) {
        crate::transcript_search::restore_snapshot(app);
    }
    app.rail.window = None;
    app.tasks_panel.close_output();
    app.transcript_search.search.focused = false;
    crate::selection::clear_region(app, crate::selection::RegionId::RailWindow);
}

/// Whether [`close_window`] closes something: the goal window's panel, or the window the keyboard is on other than a child view.
pub fn closes_window(app: &App) -> bool {
    let on_window = app.focus().is_rail_surface();
    goal_panel_open(app)
        || open_item(app)
            .filter(|_| on_window)
            .is_some_and(|item| closes(app, item))
}

fn goal_panel_open(app: &App) -> bool {
    app.focus() == Focus::Goal && window(app) == Some(Item::Goal)
}

/// Close the window the keyboard is on, so Ctrl+C never clears a draft it hides; false when none is.
pub fn close_window(app: &mut App) -> bool {
    if !closes_window(app) {
        return false;
    }
    // The goal window's edit or clear panel goes first, back to the window.
    if goal_panel_open(app) {
        app.goal.panel = None;
        return true;
    }
    open_item(app).is_some_and(|item| close(app, item))
}

/// Close `item`'s open window back to the rail, letters hidden; false for a child view, which only Esc leaves.
pub(super) fn close(app: &mut App, item: Item) -> bool {
    app.rail.letters = false;
    if !closes(app, item) {
        return false;
    }
    match item {
        Item::Loops => crate::loops::close(app),
        Item::Tasks | Item::Prs | Item::Goal | Item::Plan | Item::Search => close_text(app),
        Item::Agents => crate::subagents::leave_list(app),
    }
    true
}

/// Whether [`close`] closes `item`: every window but a child view, which only Esc leaves.
fn closes(app: &App, item: Item) -> bool {
    item != Item::Agents || app.subagents.viewed_subagent_id.is_none()
}

/// Close the picker in the box's place, as its Esc would, or set an approval or question aside under the rail, so a chip click lands; false when it holds input.
pub fn leave_box(app: &mut App, client: &Arc<Client>) -> bool {
    match app.focus() {
        Focus::Composer => return true,
        // Set the answer aside, then leave what it covered: a rail window closes so the box shows under the rail, a picker closes as its Esc would.
        Focus::Approval | Focus::Question if !app.rail.above_answer => {
            app.rail.above_answer = true;
            if app.focus().is_rail_surface() || super::loop_list(app) {
                if let Some(item) = open_item(app) {
                    // A child view, which `close` keeps, goes back to the main chat as its Esc does.
                    if !close(app, item) {
                        crate::subagents::show_main_chat(app, true);
                    }
                }
            }
            if !leave_box(app, client) {
                app.rail.above_answer = false;
                return false;
            }
        }
        // Already set aside, with nothing else open: the rail goes above it.
        Focus::Approval | Focus::Question => return true,
        focus if focus.is_rail_surface() => return true,
        // The loop list is the loops chip's window: the chip or the rail takes over from it.
        Focus::Loops if super::loop_list(app) => return true,
        Focus::Loops if app.loops.form.is_none() => crate::loops::close(app),
        focus => match picker_close(focus) {
            Some(close) => close(app, client),
            None => return false,
        },
    }
    true
}

/// Whether [`leave_box`] closes the focused picker, which it keeps while it holds input.
pub fn picker_leaves_box(app: &App) -> bool {
    picker_close(app.focus()).is_some()
}

/// How the picker in the box's place closes as its Esc would.
fn picker_close(focus: Focus) -> Option<fn(&mut App, &Arc<Client>)> {
    let close: fn(&mut App, &Arc<Client>) = match focus {
        Focus::ThemePicker => |app, _| crate::theme_picker::cancel(app),
        Focus::ModelPicker => |app, _| crate::model_picker::cancel(app),
        Focus::OrgPicker => |app, _| crate::org_picker::cancel(app),
        Focus::ThinkingPicker => |app, _| crate::thinking_picker::cancel(app),
        Focus::ModePicker => |app, _| crate::mode_picker::cancel(app),
        Focus::LogLevelPicker => crate::log_level_picker::apply,
        Focus::Mcp => |app, _| crate::mcp::close(app),
        Focus::Plugins => |app, _| crate::plugins::close(app),
        Focus::Skills => |app, _| crate::skills_browser::close(app),
        Focus::ContextApp => |app, _| crate::context_app::close(app),
        Focus::Scratchpad => |app, _| crate::scratchpad::close(app),
        Focus::UsageApp => |app, _| crate::usage_app::close(app),
        Focus::Rewind => |app, _| crate::rewind::quit(app),
        _ => return None,
    };
    Some(close)
}

/// Ctrl+X while a box fills the input box's place under the rail: leave it like a chip click, then enter navigation mode; a box that stays open keeps the key.
pub fn enter_from_box(app: &mut App, client: &Arc<Client>, key: &KeyEvent) -> bool {
    // The rail already above the box toggles its own letters.
    if app.focus() == Focus::Rail {
        return false;
    }
    // An approval or question can still reach the conversation and the footer with no chip.
    let answering = matches!(app.focus(), Focus::Approval | Focus::Question);
    let over_box = app.view.bottom_app.is_some() && (answering || !super::items(app).is_empty());
    if !is_toggle_key(key) || !over_box || !leave_box(app, client) {
        return false;
    }
    enter(app);
    true
}
