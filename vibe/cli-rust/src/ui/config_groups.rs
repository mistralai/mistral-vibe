//! `/config` group sidebar: each group with its setting count.

use ratatui::layout::Rect;
use ratatui::style::Modifier;
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::{list_cursor, scrollbar, theme};
use crate::app::App;
use crate::config::{self, Pane, COMMON};
use crate::mouse::{register_region, MouseTarget};

/// The sidebar's width: the longest name, its marker, a change dot and the count.
pub(super) fn width(app: &App) -> u16 {
    let name = app
        .config_screen
        .groups
        .iter()
        .map(|group| group.name.width())
        .max()
        .unwrap_or(0);
    (name + 10).clamp(20, 30) as u16
}

/// One row per group; `described` (the narrow screen's group page) adds each description when it fits.
pub(super) fn draw(app: &mut App, f: &mut Frame, area: Rect, described: bool) {
    let groups = app.config_screen.groups.clone();
    let lines = lines(&groups, described, area.height);
    let rows = Rect::new(area.x, area.y, area.width.saturating_sub(1), area.height);
    register_region(app, rows, MouseTarget::ConfigGroups);
    let offset = app.config_screen.group_list.layout(&lines, rows);
    let selected = app.config_screen.group_list.selected();
    let searching = !app.config_screen.search.query.trim().is_empty();
    let focused = config::pane(app) == Pane::Groups;
    let fields = &app.config_screen.fields;
    let bg = theme::background();
    let buf = f.buffer_mut();
    let mut previous = None;
    for (line, option) in lines
        .iter()
        .enumerate()
        .skip(offset)
        .take(rows.height.into())
    {
        let y = rows.y + (line - offset) as u16;
        let Some(index) = *option else {
            previous = None;
            continue;
        };
        let group = &groups[index];
        let open = index == selected && !searching;
        let (text, dim) = list_cursor::styles_on(focused && open, bg);
        let row = Rect::new(rows.x, y, rows.width, 1);
        if focused && open {
            buf.set_style(row, text);
        }
        let x = rows.x + 2;
        if previous == Some(index) {
            let width = usize::from(rows.width.saturating_sub(2));
            buf.set_stringn(x, y, &group.description, width, dim);
            continue;
        }
        previous = Some(index);
        let current = open && !focused;
        let marker = list_cursor::marker_style(text, current);
        buf.set_string(rows.x, y, list_cursor::marker(current), marker);
        let count = config::members(fields, &group.name).count().to_string();
        let count_x = row.right().saturating_sub(count.width() as u16 + 1);
        buf.set_string(count_x, y, &count, dim);
        let name = if open {
            text.add_modifier(Modifier::BOLD)
        } else {
            text
        };
        let room = usize::from(count_x.saturating_sub(x + 3));
        let label = crate::utils::text::ellipsize(&group.name, room);
        buf.set_string(x, y, label, name);
    }
    let target = MouseTarget::ConfigGroups;
    scrollbar::column(app, f, target, rows.right(), rows, lines.len(), offset);
}

/// The option on each line: a blank line under Common, and a second line per group when described.
fn lines(groups: &[config::Group], described: bool, height: u16) -> Vec<Option<usize>> {
    let per = match described && usize::from(height) > groups.len() * 2 {
        true => 2,
        false => 1,
    };
    let mut lines = Vec::new();
    for (index, group) in groups.iter().enumerate() {
        lines.extend(std::iter::repeat_n(Some(index), per));
        if group.name == COMMON && index + 1 < groups.len() {
            lines.push(None);
        }
    }
    lines
}
