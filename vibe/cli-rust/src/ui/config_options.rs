//! `/config` settings rows: the readable name, the value and where it comes from.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::Frame;
use serde_json::Value;
use unicode_width::UnicodeWidthStr;

use super::{list_cursor, scrollbar, theme};
use crate::app::App;
use crate::config::{self, ConfigField, Pane};
use crate::mouse::{register_region, MouseTarget};
use crate::utils::text::ellipsize;

/// Rows narrower than this drop the origin badge.
const BADGE_MIN: u16 = 64;

pub(super) fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let editing = app.config_screen.edit.is_some();
    app.config_screen.list_rows = usize::from(area.height);
    register_region(app, area, MouseTarget::Config);
    let fields: Vec<ConfigField> = config::filtered(app).into_iter().cloned().collect();
    let bg = theme::background();
    if fields.is_empty() {
        let note = theme::dim(theme::muted()).bg(bg);
        let text = match app.config_screen.loading {
            true => "Loading settings…",
            false => "No settings match",
        };
        f.buffer_mut()
            .set_stringn(area.x + 2, area.y, text, area.width.into(), note);
        return;
    }
    let rows = Rect::new(area.x, area.y, area.width.saturating_sub(2), area.height);
    let offset = app.config_screen.list.layout_rows(fields.len(), rows);
    let highlighted = app.config_screen.list.selected();
    let focused = config::pane(app) == Pane::Settings;
    let tagged = !app.config_screen.search.query.trim().is_empty();
    let label_width = label_width(&fields, rows.width, tagged);
    for (index, field) in fields
        .iter()
        .enumerate()
        .skip(offset)
        .take(rows.height.into())
    {
        let row = Rect::new(rows.x, rows.y + (index - offset) as u16, rows.width, 1);
        let look = match (index == highlighted, editing) {
            (true, true) => Look::Editing,
            (true, false) if focused => Look::Lit,
            _ => Look::Plain,
        };
        draw_row(f, row, field, look, label_width, tagged);
    }
    let x = area.right().saturating_sub(1);
    scrollbar::column(app, f, MouseTarget::Config, x, rows, fields.len(), offset);
}

/// The name column: the longest name (with its group when searching), leaving the longest value its room.
fn label_width(fields: &[ConfigField], width: u16, tagged: bool) -> u16 {
    let longest = |text: fn(&ConfigField) -> usize| fields.iter().map(text).max().unwrap_or(0);
    let name = match tagged {
        true => longest(|field| field.title().width() + config::group_of(field).width() + 2),
        false => longest(|field| field.title().width()),
    };
    let value = longest(|field| field.display_value().width().min(24)).min(usize::from(width / 2));
    let room = usize::from(width).saturating_sub(value + 4);
    name.min(room).max(12) as u16
}

/// How a row shows: on the cursor bar, as the setting being edited, or plain.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Look {
    Plain,
    Lit,
    Editing,
}

fn draw_row(f: &mut Frame, row: Rect, field: &ConfigField, look: Look, label: u16, tagged: bool) {
    let (text, dim) = match look {
        Look::Editing => {
            let bg = theme::surface();
            let text = Style::default()
                .fg(theme::foreground())
                .bg(bg)
                .add_modifier(Modifier::BOLD);
            (text, theme::dim(theme::muted()).bg(bg))
        }
        look => list_cursor::styles_on(look == Look::Lit, theme::background()),
    };
    let buf = f.buffer_mut();
    if look != Look::Plain {
        buf.set_style(row, text);
    }
    let x = row.x + 2;
    let name = ellipsize(field.title(), label.into());
    buf.set_string(x, row.y, &name, text);
    let used = name.width() as u16;
    let group = config::group_of(field);
    if tagged && used + 2 + group.width() as u16 <= label {
        buf.set_string(x + used + 2, row.y, group, dim);
    }
    let badge = badge(field).filter(|_| row.width >= BADGE_MIN);
    let badge_width = badge.as_ref().map_or(0, |badge| badge.width() as u16 + 2);
    if let Some(badge) = &badge {
        let style = list_cursor::accent(dim, badge_color(field));
        let badge_x = row.right().saturating_sub(badge.width() as u16);
        buf.set_string(badge_x, row.y, badge, style);
    }
    let value_x = x + label + 2;
    let room = row.right().saturating_sub(value_x + badge_width);
    let value = Line::from(value_spans(field, text, usize::from(room)));
    buf.set_line(value_x, row.y, &value, room);
}

/// Whether a layer above the defaults sets the value.
pub(super) fn changed(field: &ConfigField) -> bool {
    field.origin() != "default"
}

fn badge_color(field: &ConfigField) -> ratatui::style::Color {
    match field.writable {
        true => theme::primary(),
        false => theme::warning(),
    }
}

/// Where a changed value comes from, in one word.
fn badge(field: &ConfigField) -> Option<String> {
    if !changed(field) {
        return None;
    }
    Some(match field.origin() {
        "overrides" => "session".to_owned(),
        "environment" => "env".to_owned(),
        origin => origin.trim_end_matches("-toml").to_owned(),
    })
}

/// The value as a row or the details show it: On/Off, counts for lists, `not set` when empty.
pub(super) fn value_spans(field: &ConfigField, base: Style, width: usize) -> Vec<Span<'static>> {
    let muted = list_cursor::accent(base, theme::muted());
    let (text, style) = match &field.raw_value {
        Value::Bool(true) => (
            "● On".to_owned(),
            list_cursor::accent(base, theme::success()),
        ),
        Value::Bool(false) => ("○ Off".to_owned(), muted),
        Value::Array(items) if items.is_empty() => ("none".to_owned(), muted),
        Value::Object(items) if items.is_empty() => ("none".to_owned(), muted),
        Value::Array(items) => (count(items.len(), "item"), secondary(base)),
        Value::Object(items) => (count(items.len(), "entry"), secondary(base)),
        Value::Null => ("not set".to_owned(), muted.add_modifier(Modifier::ITALIC)),
        Value::String(text) if text.is_empty() && !field.value_labels.contains_key("") => {
            ("not set".to_owned(), muted.add_modifier(Modifier::ITALIC))
        }
        _ => (field.display_value(), base),
    };
    vec![Span::styled(ellipsize(&text, width), style)]
}

fn secondary(base: Style) -> Style {
    list_cursor::accent(base, theme::secondary())
}

fn count(n: usize, noun: &str) -> String {
    match (n, noun) {
        (1, _) => format!("1 {noun}"),
        (_, "entry") => format!("{n} entries"),
        _ => format!("{n} {noun}s"),
    }
}
