//! `/config` details of the highlighted setting: its value, origin and description.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Paragraph, Wrap};
use ratatui::Frame;

use super::{config_options, scrollbar, theme};
use crate::app::App;
use crate::config::{origin_label, ConfigField};
use crate::mouse::{register_region, MouseTarget};

/// The details as a side column (`side`) or as a strip under the list, scrolled on their own once they overflow.
pub(super) fn draw(app: &mut App, f: &mut Frame, area: Rect, field: &ConfigField, side: bool) {
    let paragraph = paragraph(field, side);
    let mut text = area;
    let mut total = paragraph.line_count(text.width);
    if total > usize::from(area.height) {
        // Room for the scrollbar.
        text.width = area.width.saturating_sub(2);
        total = paragraph.line_count(text.width);
    }
    let target = MouseTarget::ConfigDetails;
    register_region(app, area, target);
    let (offset, changed) =
        app.config_screen
            .details
            .show(&field.name, total, usize::from(area.height));
    if changed {
        // The pane shows another setting now: a selection over the old text is stale.
        crate::selection::screen::clear_details_pane(app);
    }
    let scroll = u16::try_from(offset).unwrap_or(u16::MAX);
    f.render_widget(paragraph.scroll((scroll, 0)), text);
    let x = area.right().saturating_sub(1);
    scrollbar::column(app, f, target, x, area, total, offset);
}

/// Whether the details of `field` overflow `area`, so they scroll.
pub(super) fn overflows(field: &ConfigField, side: bool, area: Rect) -> bool {
    paragraph(field, side).line_count(area.width) > usize::from(area.height)
}

/// The details' text, wrapped: the name, the value and origin, then the description.
fn paragraph(field: &ConfigField, side: bool) -> Paragraph<'static> {
    let bg = theme::background();
    let plain = Style::default().fg(theme::foreground()).bg(bg);
    let dim = theme::dim(theme::muted()).bg(bg);
    let name = Span::styled(field.title().to_owned(), plain.add_modifier(Modifier::BOLD));
    let value = Line::from(config_options::value_spans(field, plain, usize::MAX));
    let mut lines = match side {
        true => vec![Line::from(name), Line::default(), value],
        false => vec![Line::from(name)],
    };
    if side || config_options::changed(field) {
        lines.push(Line::styled(origin(field), dim));
    }
    if !field.description.is_empty() {
        if side {
            lines.push(Line::default());
        }
        let description = Style::default().fg(theme::muted()).bg(bg);
        lines.push(Line::styled(field.description.clone(), description));
    }
    Paragraph::new(lines).wrap(Wrap { trim: false })
}

/// Where the value comes from, and the default it replaces.
fn origin(field: &ConfigField) -> String {
    let from = origin_label(field.origin());
    if !field.writable {
        return format!("Set by {from}: you can't change it here.");
    }
    let place = match field.origin() {
        "default" => return "Default value".to_owned(),
        "overrides" => "Set for this session".to_owned(),
        "environment" => "Set by an environment variable".to_owned(),
        _ => format!("Set in your {from}"),
    };
    match field.default_value() {
        Some(default) => format!("{place} · default {}", field.labeled(default)),
        None => place,
    }
}
