//! Pinned todo state: the latest written list, its summary line, and the wire parse.

use serde::Deserialize;
use serde_json::Value;

/// One item of the latest `todo write` result.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct TodoItem {
    pub id: String,
    pub content: String,
    pub status: TodoStatus,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TodoStatus {
    Pending,
    InProgress,
    Completed,
    Cancelled,
}

/// The status row and plan panel glyphs.
pub fn status_icon(status: TodoStatus) -> &'static str {
    match status {
        TodoStatus::Pending => "☐",
        TodoStatus::InProgress => "▶",
        TodoStatus::Completed => "☑",
        TodoStatus::Cancelled => "☒",
    }
}

/// `done/total`, cancelled items out of the denominator.
pub fn progress_label(todos: &[TodoItem]) -> String {
    let countable = todos
        .iter()
        .filter(|todo| todo.status != TodoStatus::Cancelled)
        .count();
    let done = todos
        .iter()
        .filter(|todo| todo.status == TodoStatus::Completed)
        .count();
    format!("{done}/{countable}")
}

/// The latest written list, from settled todo effects.
#[derive(Default)]
pub struct TodoTracker {
    todos: Vec<TodoItem>,
}

impl TodoTracker {
    pub fn todos(&self) -> &[TodoItem] {
        &self.todos
    }

    pub fn record(&mut self, todos: Vec<TodoItem>) {
        self.todos = todos;
    }

    pub fn clear(&mut self) {
        self.todos.clear();
    }

    /// A history page that starts after older entries: its newest settled todo effect replaces
    /// the list, and a page without one keeps it (its effect may sit before the page).
    pub fn follow_history(&mut self, history: Option<&Vec<Value>>) {
        if let Some(todos) =
            history.and_then(|entries| entries.iter().rev().find_map(todos_from_entry))
        {
            self.todos = todos;
        }
    }

    /// Adopting a session adopts its newest settled todo effect; live events never backfill.
    pub fn seed_from_history(&mut self, history: Option<&Vec<Value>>) {
        self.todos = history
            .and_then(|entries| entries.iter().rev().find_map(todos_from_entry))
            .unwrap_or_default();
    }
}

/// The full-plan right panel (Cmd/Alt+\): a non-modal dock fed by the tracked todo list.
#[derive(Default)]
pub struct TodoSidebar {
    /// While set the panel docks on the right of the chat area.
    pub open: bool,
    /// Top line offset of the panel list, clamped at paint time.
    pub scroll: usize,
    /// Whether the last frame actually docked it; narrow terminals drop the column.
    pub visible: bool,
}

impl TodoSidebar {
    /// Open and laid out beside the session screen, so it takes Esc.
    pub fn docked(&self) -> bool {
        self.open && self.visible
    }

    /// Undock on Esc; a dropped or already-closed panel lets the key through.
    pub fn close(&mut self) -> bool {
        let docked = self.docked();
        self.open &= !docked;
        docked
    }
}

/// Reads raw wire JSON, so it checks the effect tag itself.
pub fn todos_from_entry(raw: &Value) -> Option<Vec<TodoItem>> {
    let state = &raw["state"];
    let todo = raw["type"] == "effect" && raw["detail"]["kind"] == "todo";
    if !todo || state["status"] != "completed" {
        return None;
    }
    Vec::<TodoItem>::deserialize(&state["output"]["todos"]).ok()
}
