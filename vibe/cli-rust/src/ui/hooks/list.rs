//! `/hooks` list lines: a heading per file (where it sits, then its path), its hooks as `name  event  match`, and the deletion's confirmation.

use ratatui::style::Modifier;

use crate::hooks::rows::{self, Row};
use crate::hooks::{Confirm, State};
use crate::server::{HookEntry, HookFile};
use crate::ui::visual_lines::{option_lines, text, wrap_folded, wrap_indented, VisualLine};
use crate::ui::{list_cursor, theme};
use crate::utils::paths::collapse_home;
use crate::utils::text::ellipsize;

const GAP: &str = "  ";

/// Hook rows stay on one line, clipped; headings, notes and problems wrap.
pub(super) fn lay_out(state: &State, width: usize) -> Vec<VisualLine> {
    let rows = rows::rows(state);
    let widths = columns(state, &rows);
    let selected = state.list.selected();
    option_lines(&rows, selected, Row::selectable, |row, highlighted| {
        let (base, dim) = list_cursor::styles(highlighted);
        let muted = base.fg(theme::muted());
        match row {
            Row::File(file) => {
                let (label, path) = rows::heading(&state.hooks.files[*file]);
                let mut chars = text(
                    &label,
                    base.fg(theme::primary()).add_modifier(Modifier::BOLD),
                );
                chars.extend(text(&format!(" · {path}"), dim));
                vec![chars]
            }
            Row::Hook(file, hook) => {
                let hook = &state.hooks.files[*file].hooks[*hook];
                let matched = hook.r#match.as_deref().unwrap_or("");
                let name = list_cursor::padded(&ellipsize(&hook.name, widths.0), widths.0);
                let kind = list_cursor::padded(&hook.kind, widths.1);
                let mut chars = text(&format!("  {name}"), base);
                chars.extend(text(&format!("{GAP}{kind}{GAP}{matched}"), dim));
                chars.truncate(width);
                vec![chars]
            }
            Row::Note(_, note) => wrap_indented(&format!("  {note}"), muted, width),
            Row::Problem(file) => {
                let problem = state.hooks.files[*file].problem.as_deref().unwrap_or("");
                wrap_indented(
                    &format!("  ! {problem}"),
                    base.fg(theme::text_warning()),
                    width,
                )
            }
            Row::Untrusted => {
                let path = state.hooks.untrusted_project_file.as_deref().unwrap_or("");
                wrap_indented(&rows::untrusted(path), muted, width)
            }
            Row::Blank => vec![Vec::new()],
        }
    })
}

/// The name and event columns' widths, so the three columns line up across files.
fn columns(state: &State, rows: &[Row]) -> (usize, usize) {
    let mut widths = (0, 0);
    for row in rows {
        if let Row::Hook(file, hook) = row {
            let hook = &state.hooks.files[*file].hooks[*hook];
            widths.0 = widths.0.max(hook.name.chars().count()).min(28);
            widths.1 = widths.1.max(hook.kind.len());
        }
    }
    widths
}

/// The question in the error color, the file it edits, then `Cancel` and `Delete` with the focused one highlighted.
pub(super) fn lay_out_confirm(confirm: &Confirm, width: usize) -> Vec<VisualLine> {
    let (base, dim) = list_cursor::styles(false);
    let error = base.fg(theme::text_error()).add_modifier(Modifier::BOLD);
    let question = format!("  Delete hook {}?", confirm.name);
    let warning = format!("  It is removed from {}.", collapse_home(&confirm.path));
    let mut out: Vec<VisualLine> = wrap_indented(&question, error, width)
        .into_iter()
        .chain(wrap_indented(&warning, dim, width))
        .map(|chars| VisualLine::plain(&chars))
        .collect();
    out.push(VisualLine::plain(&[]));
    let (cancel, delete) = match confirm.delete_focused {
        true => (base, list_cursor::style()),
        false => (list_cursor::style(), base.fg(theme::text_error())),
    };
    let mut buttons = text("  ", base);
    buttons.extend(text(" Cancel ", cancel));
    buttons.extend(text("  ", base));
    buttons.extend(text(" Delete ", delete));
    out.push(VisualLine::plain(&buttons));
    out
}

/// The highlighted hook's details, `label  value` with values wrapped under themselves.
pub(super) fn lay_out_details(state: &State, width: usize) -> Vec<VisualLine> {
    rows::highlighted(state).map_or_else(Vec::new, |(file, hook)| details(file, hook, width))
}

/// Rows the tallest hook's details take, so the pane keeps its height as the highlight moves.
pub(super) fn details_height(state: &State, width: usize) -> usize {
    let files = state.hooks.files.iter();
    files
        .flat_map(|file| {
            file.hooks
                .iter()
                .map(move |hook| details(file, hook, width).len())
        })
        .max()
        .unwrap_or(0)
}

fn details(file: &HookFile, hook: &HookEntry, width: usize) -> Vec<VisualLine> {
    let details = rows::details(file, hook);
    let label_width = details.iter().map(|d| d.label.len()).max().unwrap_or(0) + 2;
    let (base, dim) = list_cursor::styles(false);
    let indent = text(&" ".repeat(label_width), base);
    let room = width.saturating_sub(label_width).max(1);
    let mut out = Vec::new();
    for detail in details {
        let mut chars = text(&detail.value, base);
        if !detail.note.is_empty() {
            let gap = if detail.value.is_empty() { "" } else { "  " };
            chars.extend(text(&format!("{gap}{}", detail.note), dim));
        }
        for (row, wrapped) in wrap_folded(&chars, room).into_iter().enumerate() {
            let mut head = match row {
                0 => text(&list_cursor::padded(detail.label, label_width), dim),
                _ => indent.clone(),
            };
            head.extend(wrapped);
            out.push(VisualLine::plain(&head));
        }
    }
    out
}
