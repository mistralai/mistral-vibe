//! The status rail on the loading row: loops, subagents, background tasks, PRs, goal and plan, keyboard-reachable.

use std::sync::Arc;

use crate::app::App;
use crate::focus::Focus;
use crate::server::{Client, SessionStatus};

mod focus;
mod keys;
pub mod nav;
mod used;
mod window;

pub use focus::{back, enter, leave};
pub use keys::{direction, handle_key, is_toggle_key, nav_key};
pub use used::{hint_hidden, load_use, save_use};
pub use window::{
    close_window, enter_from_box, handle_window_key, leave_box, scroll, scroll_by, scroll_to,
};

/// One rail item, in the order it is painted.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Item {
    Loops,
    Agents,
    Tasks,
    Prs,
    Goal,
    Plan,
}

impl Item {
    /// The letter that jumps to the item while the rail has focus.
    pub fn letter(self) -> char {
        match self {
            Item::Loops => 'o',
            Item::Agents => 's',
            Item::Goal => 'g',
            Item::Plan => 't',
            Item::Tasks => 'b',
            Item::Prs => 'p',
        }
    }
}

/// Rail focus and the item hit map of the latest frame.
#[derive(Default)]
pub struct Rail {
    /// Whether the rail owns the keyboard; panels it opens stack above it.
    pub focused: bool,
    /// The highlighted item while focused.
    pub selected: Option<Item>,
    /// The composer or footer target navigation mode is on instead of a chip.
    pub chrome: Option<nav::Chrome>,
    /// Over an open window, Ctrl+X gives the rail the keyboard with its jump letters until the next key; the bare rail always shows them.
    pub letters: bool,
    /// Where the last letter jumped from, to return to once what it opened closes.
    pub back: Option<nav::Back>,
    /// Whether the last frame led the rail with its `Ctrl+X to navigate` hint.
    pub hint_painted: bool,
    /// Painted items as `(item, x, width)` inside `area`, for mouse routing.
    pub hits: Vec<(Item, u16, u16)>,
    /// Items the latest frame had no room for; the keyboard skips them too.
    pub hidden: Vec<Item>,
    pub area: ratatui::layout::Rect,
    /// The open window of the tasks, PR, goal or plan item; the subagent list has its own focus.
    pub window: Option<Item>,
    /// Where the goal or plan text starts; the frame resolves it, wrap width known.
    pub scroll: Scroll,
    /// The row the last frame started at, and the largest it allowed.
    pub scroll_top: usize,
    pub scroll_max: usize,
    /// Rows the last frame showed, a PageUp/PageDown step.
    pub scroll_page: usize,
    /// Ctrl+F: windows grow to the terminal's height, until toggled back.
    pub expanded: bool,
    /// Unix seconds of the last Ctrl+X or chip click, and the one the cache holds.
    pub used_at: Option<i64>,
    pub saved_at: Option<i64>,
}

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

/// Whether windows take the terminal's height; a child view keeps the transcript it shows.
pub fn expanded(app: &App) -> bool {
    app.rail.expanded && app.subagents.viewed_subagent_id.is_none()
}

/// The open tasks, PR, goal or plan window, while its item is still on the rail; a task's output stays after its task ended.
pub fn window(app: &App) -> Option<Item> {
    let output = app.tasks_panel.shown().is_some();
    app.rail
        .window
        .filter(|item| items(app).contains(item) || (*item == Item::Tasks && output))
}

/// Close a window whose item left the rail, so it never comes back with the item; an emptied rail hands the keyboard back.
pub fn prune(app: &mut App) {
    if app.rail.window.is_some() && window(app).is_none() {
        app.rail.window = None;
    }
    let elsewhere =
        app.rail.chrome.is_some() || app.session_nav.cursor.is_some() || nav::returning(app);
    if app.rail.focused && items(app).is_empty() && !elsewhere {
        leave(app);
    }
}

/// Subagent counts the rail shows: `(running, listed)`, waiting ones included in `listed`.
pub fn agent_counts(app: &App) -> (usize, usize) {
    let running = app
        .subagents
        .sessions
        .iter()
        .filter(|child| child.status == SessionStatus::Running)
        .count();
    let listed = app.subagents.list.rows.len();
    (running, listed)
}

/// The items the rail paints now, left to right: loops first, so a narrow row drops them first; the todo list is always last.
pub fn items(app: &App) -> Vec<Item> {
    let agents = app.subagents.status_list_enabled
        && app.subagents.list.shown
        && app.subagents.viewed_subagent_id.is_none()
        && agent_counts(app).1 > 0;
    [
        (!app.session.loops.is_empty(), Item::Loops),
        (agents, Item::Agents),
        (!app.session.background_tasks.is_empty(), Item::Tasks),
        (
            app.artifacts_modal.enabled && !app.session.artifacts.is_empty(),
            Item::Prs,
        ),
        // The resume prompt's row already shows the goal.
        (
            crate::ui::goal_row::height(app) == 0 && app.goal.goal.is_some(),
            Item::Goal,
        ),
        (!app.todo_tracker.todos().is_empty(), Item::Plan),
    ]
    .into_iter()
    .filter_map(|(shown, item)| shown.then_some(item))
    .collect()
}

/// The loop list with its chip on the rail: one of the rail's windows, not the add form.
pub fn loop_list(app: &App) -> bool {
    app.focus() == Focus::Loops && app.loops.form.is_none() && loops_open(app)
}

/// The loop manager is open with its chip on the rail.
fn loops_open(app: &App) -> bool {
    app.loops.open && items(app).contains(&Item::Loops)
}

/// The items on the rail minus those the latest frame had no room for.
pub(crate) fn painted(app: &App) -> Vec<Item> {
    let mut items = items(app);
    items.retain(|item| !app.rail.hidden.contains(item));
    items
}

/// The highlighted item, falling back to the first painted one when it left the rail.
pub fn selected(app: &App) -> Option<Item> {
    let items = painted(app);
    app.rail
        .selected
        .filter(|item| items.contains(item))
        .or_else(|| items.first().copied())
}

/// Open what an item stands for; the rail keeps focus underneath, so closing it comes back here.
pub fn open(app: &mut App, client: &Arc<Client>, item: Item) {
    crate::completion_manager::dismiss(app);
    app.rail.selected = Some(item);
    app.rail.chrome = None;
    crate::session_nav::leave(app);
    app.rail.letters = false;
    crate::selection::clear_region(app, crate::selection::RegionId::RailWindow);
    if app.subagents.viewed_subagent_id.is_some() && item != Item::Agents {
        crate::subagents::show_main_chat(app, true);
    } else if app.subagents.list.focused && app.subagents.viewed_subagent_id.is_none() {
        crate::subagents::leave_list(app);
    }
    app.rail.window = None;
    app.tasks_panel.close_output();
    if item != Item::Loops {
        crate::loops::close(app);
    }
    match item {
        // Opening the open manager again keeps its highlight and scroll.
        Item::Loops if app.loops.open => {}
        Item::Loops => crate::loops::open(app),
        Item::Agents => {
            crate::subagents::focus_first(app);
        }
        Item::Tasks => {
            app.tasks_panel.list.reset();
            app.rail.window = Some(item);
        }
        Item::Prs => crate::artifacts_modal::open(app, client),
        Item::Goal => window::show_text(app, item, Scroll::Row(0)),
        Item::Plan => window::show_text(app, item, Scroll::Current),
    }
}

/// The openable item painted at `(column, row)` in the latest frame.
pub fn item_at(app: &App, column: u16, row: u16) -> Option<Item> {
    // A tool approval or a question waits for its answer, so the rail under it is inert.
    let answering = matches!(app.focus(), Focus::Approval | Focus::Question);
    if row != app.rail.area.y || answering {
        return None;
    }
    app.rail
        .hits
        .iter()
        .find(|(_, x, width)| (*x..x + width).contains(&column))
        .map(|(item, _, _)| *item)
}

/// The openable item under the mouse, tinted like a hovered button.
pub fn hovered(app: &App) -> Option<Item> {
    let (column, row) = app.view.mouse_position?;
    item_at(app, column, row)
}

/// A click on a painted item opens it, or closes its open window; either way the keyboard goes back to the prompt.
pub fn click(app: &mut App, client: &Arc<Client>, column: u16, row: u16) {
    if let Some(item) = item_at(app, column, row) {
        leave(app);
        used::mark_used(app);
        // A second click on the open window's chip closes it.
        if open_item(app) == Some(item) && window::close(app, item) {
            return;
        }
        open_recorded(app, client, item, "rail");
    }
}

/// `open`, recording `/pr` and `/loop` when their window was not already open: a click is `rail`, a key in Ctrl+X navigation mode `navigation`, as for `/model`; from the bare navigation mode, closing it comes back where the cursor was.
pub(crate) fn open_recorded(app: &mut App, client: &Arc<Client>, item: Item, entry_point: &str) {
    let was_open = open_item(app) == Some(item);
    let here = (app.rail.focused && !window_open(app)).then(|| nav::here(app));
    open(app, client, item);
    if let Some(here) = here {
        app.rail.back = here;
    }
    if was_open {
        return;
    }
    match item {
        Item::Prs => crate::telemetry::slash_command_clicked(app, "/pr", entry_point),
        Item::Loops => crate::telemetry::slash_command_clicked(app, "/loop", entry_point),
        _ => {}
    }
}

/// Whether an item's window is open: the loop manager, the subagent list or a child view counts too.
pub fn window_open(app: &App) -> bool {
    open_item(app).is_some()
}

/// The item whose window is open: the loop manager, the tasks, PR, goal or plan window, or the subagent list and child view.
pub fn open_item(app: &App) -> Option<Item> {
    let list = app.subagents.list.focused || app.subagents.viewed_subagent_id.is_some();
    let loops = loops_open(app).then_some(Item::Loops);
    loops
        .or_else(|| window(app))
        .or_else(|| list.then_some(Item::Agents))
}

/// ←→ in an open window: open the previous or next item's window, wrapping at both ends.
pub fn switch(app: &mut App, client: &Arc<Client>, right: bool) {
    let items = painted(app);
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
