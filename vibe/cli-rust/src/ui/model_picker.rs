//! `/model` picker bottom-app: a bordered box with a title, the `/` search row,
//! the option list (a leading Default row with a `(currently …)` hint, `›` on
//! the current choice, no live preview), a note on a locked row, and a hint.

use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::Frame;

use super::browser_box::{GUTTER, SCROLLBAR_GUTTER};
use super::theme::{self, on_bg};
use super::{hint_line, list_cursor, popup_box, scrollbar, search_field};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::model_picker::{self, Row};
use crate::mouse::MouseTarget;
use crate::search_field as search_model;
use crate::utils::text::wrap_hard;

/// Footer hints: the shared pick hints plus search.
const HINTS: &[Hint] = &[
    hints::NAVIGATE,
    (key::ENTER, action::SAVE),
    ("s", action::SESSION_ONLY),
    hints::SEARCH,
    hints::CANCEL,
];

/// Footer hints on a locked row that offers the upgrade link.
const UPGRADE_HINTS: &[Hint] = &[
    hints::NAVIGATE,
    (key::ENTER, action::UPGRADE),
    ("c", action::COPY_UPGRADE_LINK),
    hints::SEARCH,
    hints::CANCEL,
];

/// Footer hints on a locked row without the link: nothing to do on it.
const LOCKED_HINTS: &[Hint] = &[hints::NAVIGATE, hints::SEARCH, hints::CANCEL];

const TITLE: &str = "Select Model";

/// Rows around the options: 2 borders, title, search, blank, margin-top, help.
const CHROME: u16 = 7;

/// Draw the whole screen with the picker replacing the input box; the chat
/// shrinks to make room for the bottom-app.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let rows = model_picker::rows(app);
    let notes = notes(app, area.width.saturating_sub(4));
    let visible = (area.height as usize / 2).min(rows.len());
    let height = visible as u16 + chrome(app, area.width, &notes);
    let kind = super::bottom_app::Kind::Model;
    super::bottom_app::draw(app, f, area, height, kind, |app, f, area| {
        draw_box(app, f, area, &rows, &notes)
    });
}

/// The rows around the options: `CHROME`, the wrapped footer and the note.
fn chrome(app: &App, width: u16, notes: &[String]) -> u16 {
    CHROME + hint_line::extra(&footer(app), width) + notes.len() as u16
}

/// The note under the list, wrapped to `width`.
fn notes(app: &App, width: u16) -> Vec<String> {
    model_picker::note(app).map_or_else(Vec::new, |note| wrap_hard(&note, width as usize))
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect, rows: &[Row], notes: &[String]) {
    let footer = footer(app);
    // A box too short for the note drops it rather than drawing nothing.
    let shown_notes: &[String] = if area.height < chrome(app, area.width, notes) {
        &[]
    } else {
        notes
    };
    let chrome = chrome(app, area.width, shown_notes);
    if area.height < chrome {
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    let title_end = popup_box::title(f, area, TITLE);
    let (bx, by, w, h) = (area.x, area.y, area.width, area.height);
    if app.model_picker.checks_in_flight > 0 {
        let style = on_bg::muted();
        let room = (bx + w).saturating_sub(title_end + 2) as usize;
        let label = format!("  · {}", model_picker::CHECKING_LABEL);
        f.buffer_mut()
            .set_stringn(title_end, by + 1, label, room, style);
    }

    search_field::draw_under_title(
        app,
        f,
        area,
        |app| &mut app.model_picker.search,
        "Search models",
        MouseTarget::ModelPicker,
    );

    let visible = h.saturating_sub(chrome) as usize;
    let top = by + 4;
    let total = rows.len();
    let list_area = Rect::new(bx + 1, top, w.saturating_sub(2), visible as u16);
    // Without overflow there is no scrollbar gutter, so the options span one
    // column further right (Textual `OptionList` option width).
    let has_scrollbar = total > visible;
    let gutter = if has_scrollbar {
        SCROLLBAR_GUTTER
    } else {
        GUTTER
    };
    let options = Rect::new(bx + 3, top, w.saturating_sub(gutter), visible as u16);
    let lines: Vec<_> = rows
        .iter()
        .enumerate()
        .map(|(i, row)| row.selectable().then_some(i))
        .collect();
    let offset = app.model_picker.list.layout(&lines, options);
    crate::mouse::register_region(app, list_area, MouseTarget::ModelPicker);

    let current = model_picker::current_row(app);
    for (y, i) in (top..).zip((offset..total).take(visible)) {
        let marks = Marks {
            highlighted: i == app.model_picker.list.selected(),
            current: current == Some(rows[i]),
        };
        draw_option(
            app,
            f,
            Rect {
                y,
                height: 1,
                ..options
            },
            rows[i],
            marks,
        );
    }

    let target = MouseTarget::ModelPicker;
    scrollbar::column(app, f, target, bx + w - 4, options, total, offset);

    let notes_top =
        (by + h).saturating_sub(2 + hint_line::extra(&footer, w) + shown_notes.len() as u16);
    let style = theme::muted_style().bg(theme::background());
    draw_notes(
        f,
        Rect::new(bx + 2, notes_top, w.saturating_sub(4), 0),
        shown_notes,
        style,
    );
    hint_line::draw_footer(f, area, &footer);
}

fn draw_notes(f: &mut Frame, at: Rect, notes: &[String], style: Style) {
    for (y, line) in (at.y..).zip(notes) {
        f.buffer_mut()
            .set_stringn(at.x, y, line, at.width as usize, style);
    }
}

fn footer(app: &App) -> Vec<Hint> {
    let search = &app.model_picker.search;
    let list = match model_picker::highlighted_locked(app) {
        Some((_, Some(model_picker::Offer::Upgrade(_)))) => UPGRADE_HINTS,
        Some(_) => LOCKED_HINTS,
        None => HINTS,
    };
    search_model::hints(search.focused, !search.query.is_empty(), list)
}

/// Whether a row takes the list cursor and whether it is the current choice.
struct Marks {
    highlighted: bool,
    current: bool,
}

/// One option row: the `›`/blank marker, the label, and (Default row) the dim hint.
fn draw_option(app: &App, f: &mut Frame, area: Rect, row: Row, marks: Marks) {
    let is_hl = marks.highlighted && row.selectable();
    let current = marks.current;
    let (x, y) = (area.x, area.y);
    // A highlighted row is bold across the whole option (block cursor); a current-but-unhighlighted row bolds only its label.
    let (_, name_style, dim) = list_cursor::marked_row(f, area, is_hl, current);
    match row {
        Row::Note => {
            f.buffer_mut()
                .set_string(x + 2, y, model_picker::NO_MATCHES_LABEL, dim);
        }
        Row::Gap => {}
        // Outdented to the marker column, so it reads as a heading, not a model.
        Row::NeedsApiKey => {
            f.buffer_mut()
                .set_string(x, y, model_picker::NEEDS_API_KEY_LABEL, dim);
        }
        Row::UpgradeToUse => {
            f.buffer_mut()
                .set_string(x, y, model_picker::UPGRADE_TO_USE_LABEL, dim);
        }
        // Dimmed whole: the plan locks it.
        Row::Locked(m) => {
            let label = app.model_picker.locked[m].display_name.as_str();
            f.buffer_mut().set_string(x + 2, y, label, dim);
        }
        Row::Default => {
            let label = model_picker::DEFAULT_LABEL;
            f.buffer_mut().set_string(x + 2, y, label, name_style);
            let hint = format!("  (currently {})", app.model_picker.default_display_name);
            let hint_x = x + 2 + label.chars().count() as u16;
            f.buffer_mut().set_string(hint_x, y, hint, dim);
        }
        Row::Model(m) => {
            let model = &app.model_picker.models[m];
            let label = model.display_name.as_str();
            f.buffer_mut().set_string(x + 2, y, label, name_style);
            if let Some(missing) = &model.missing_api_key {
                let hint_x = x + 2 + label.chars().count() as u16;
                let hint = format!("  {}", missing.env_var);
                f.buffer_mut().set_string(hint_x, y, hint, dim);
            }
        }
    }
}
