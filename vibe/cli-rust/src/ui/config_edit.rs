//! Nested config editor with disjoint, content-sized regions.

mod layout;
mod persistence;

use ratatui::layout::{Margin, Rect};
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Clear, Paragraph};
use ratatui::Frame;

use super::{composer_layout::ComposerLayout, scrollbar, tab_cells::cells, theme};
use crate::app::App;
use crate::config_edit::{self, ConfigEdit};
use crate::config_fields::ConfigField;
use crate::hints::{self, action, key, Hint};
pub(super) use layout::draw_too_small;
use layout::{height, paragraph, Layout};

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let Some(edit) = app.config_screen.edit.as_mut() else {
        return;
    };
    let writable = edit.field.writable;
    let values = if writable {
        config_edit::choices(&edit.field)
    } else {
        Vec::new()
    };
    let choices: Vec<_> = values
        .iter()
        .map(|choice| config_edit::choice_label(&edit.field, choice))
        .collect();
    let help = if writable {
        help(
            area.width.saturating_sub(8).min(80) < 66,
            &choices,
            &edit.field,
        )
    } else {
        vec![(key::NAV, action::SCROLL), hints::BACK]
    };
    let Some(layout) = Layout::new(edit, &choices, area, &help) else {
        draw_too_small(
            app,
            f,
            area,
            "Enlarge terminal to edit this setting. Esc cancel",
        );
        return;
    };
    let bg = theme::surface();
    f.render_widget(Clear, layout.modal);
    f.buffer_mut()
        .set_style(layout.modal, Style::default().bg(bg));
    f.render_widget(
        Block::default()
            .borders(Borders::ALL)
            .border_style(Style::default().fg(theme::primary()).bg(bg))
            .title(Line::from(vec![
                Span::raw("─ "),
                Span::styled(
                    edit.field.name.as_str(),
                    Style::default().add_modifier(Modifier::BOLD),
                ),
                Span::raw(" "),
            ])),
        layout.modal,
    );
    let mut description = edit.field.description.clone();
    if writable && choices.is_empty() && config_edit::is_multiline(&edit.field) {
        if !description.is_empty() {
            description.push('\n');
        }
        description.push_str(if edit.field.kind == "list" {
            "One item per line."
        } else {
            "Edit as JSON."
        });
    }
    f.render_widget(
        paragraph(&description).style(theme::dim(theme::muted())),
        Rect::new(
            layout.main.x,
            layout.main.y,
            layout.main.width,
            layout.description_height,
        ),
    );
    let editor = layout.editor();
    let (scrollbar, overflows) = if choices.is_empty() {
        (None, input(f, editor, edit, writable))
    } else {
        (Some(draw_choices(f, editor, edit, &choices)), false)
    };
    persistence::inspector(f, layout.side, &edit.field);
    f.render_widget(
        Paragraph::new("─".repeat(usize::from(layout.targets.width)))
            .style(Style::default().fg(theme::muted())),
        Rect::new(
            layout.targets.x,
            layout.targets.y - 2,
            layout.targets.width,
            1,
        ),
    );
    persistence::controls(
        f,
        layout.targets,
        &edit.field,
        &app.config_screen.targets,
        edit.target,
    );
    // A locked value offers scrolling only when it does not fit its box.
    let help = if writable || overflows {
        &help[..]
    } else {
        &[hints::BACK][..]
    };
    super::hint_line::draw(f, layout.help, help);
    if let Some(error) = &edit.error {
        f.render_widget(
            Paragraph::new(error.as_str()).style(Style::default().fg(theme::error())),
            Rect::new(
                layout.targets.x,
                layout.targets.y - 3,
                layout.targets.width,
                1,
            ),
        );
    }
    crate::mouse::register_region(app, layout.modal, crate::mouse::MouseTarget::Blocked);
    if !choices.is_empty() || !writable {
        crate::mouse::register_region(app, editor, crate::mouse::MouseTarget::ConfigEditor);
    }
    if let Some((total, offset)) = scrollbar {
        let target = crate::mouse::MouseTarget::ConfigEditor;
        let x = editor.right().saturating_sub(2);
        scrollbar::column(app, f, target, x, editor, total, offset);
    }
}

/// The draft in its box; a locked field's value shows without a caret, in a muted box.
/// Returns whether the value has more rows than the box shows.
fn input(f: &mut Frame, mut area: Rect, edit: &mut ConfigEdit, caret: bool) -> bool {
    if !config_edit::is_multiline(&edit.field) {
        area.height = area.height.min(3);
    }
    let block = Block::default()
        .borders(Borders::ALL)
        .border_style(Style::default().fg(if caret {
            theme::primary()
        } else {
            theme::muted()
        }));
    let inner = layout::input_inner(area);
    edit.input_width = Some(inner.width);
    f.render_widget(block, area);
    let cursor_style = theme::block_caret(Style::default());
    let layout = ComposerLayout::hard_wrapped(&edit.draft, edit.cursor, inner.width);
    let visible = usize::from(inner.height);
    let hidden = layout.rows().count().saturating_sub(visible);
    let offset = if caret {
        layout.viewport_top(edit.scroll, visible)
    } else {
        edit.scroll.min(hidden)
    };
    edit.scroll = offset;
    let rows = layout
        .rows()
        .skip(offset)
        .take(visible)
        .map(|row| {
            let Some(at) = layout.caret_in(row).filter(|_| caret) else {
                return Line::raw(row.shown(..));
            };
            let (lo, hi) = cells(row.text, row.column)
                .map(|cell| (cell.byte, cell.byte + cell.symbol.len()))
                .find(|&(_, hi)| hi > at)
                .unwrap_or((at, at));
            Line::from(vec![
                Span::raw(row.shown(..lo)),
                Span::styled(
                    if lo == hi {
                        " ".to_owned()
                    } else {
                        row.shown(lo..hi)
                    },
                    cursor_style,
                ),
                Span::raw(row.shown(hi..)),
            ])
        })
        .collect::<Vec<_>>();
    f.render_widget(
        Paragraph::new(rows).style(Style::default().fg(theme::foreground())),
        inner,
    );
    hidden > 0
}

pub fn vertical_cursor(edit: &ConfigEdit, down: bool) -> usize {
    let Some(width) = edit.input_width else {
        return edit.cursor;
    };
    ComposerLayout::hard_wrapped(&edit.draft, edit.cursor, width)
        .vertical_offset(down)
        .0
}

fn draw_choices(
    f: &mut Frame,
    area: Rect,
    edit: &mut ConfigEdit,
    choices: &[String],
) -> (usize, usize) {
    let mut content = area.inner(Margin::new(1, 0));
    let visible = usize::from(area.height);
    if choices
        .iter()
        .map(|label| usize::from(height(label, content.width)))
        .sum::<usize>()
        > visible
    {
        content.width = content.width.saturating_sub(2);
    }
    let heights: Vec<usize> = choices
        .iter()
        .map(|label| usize::from(height(label, content.width)))
        .collect();
    let lines: Vec<_> = heights
        .iter()
        .enumerate()
        .flat_map(|(index, count)| std::iter::repeat_n(Some(index), *count))
        .collect();
    let total = lines.len();
    let overflows = total > visible;
    let offset = edit.list.layout(&lines, content);
    let selected = edit.list.selected();
    let mut row = 0;
    for (index, (label, count)) in choices.iter().zip(heights).enumerate() {
        let end = row + count;
        let start = row.max(offset);
        let bottom = end.min(offset + visible);
        if start < bottom {
            let rect = Rect::new(
                content.x,
                content.y + (start - offset) as u16,
                content.width,
                (bottom - start) as u16,
            );
            let (style, _) = super::list_cursor::styles_on(index == selected, theme::surface());
            if index == selected {
                f.buffer_mut().set_style(
                    Rect::new(
                        rect.x,
                        rect.y,
                        area.width - 2 - u16::from(overflows),
                        rect.height,
                    ),
                    style,
                );
            }
            f.render_widget(
                paragraph(label)
                    .scroll(((start - row) as u16, 0))
                    .style(style),
                rect,
            );
        }
        row = end;
        if row >= offset + visible {
            break;
        }
    }
    (total, offset)
}

/// The footer: a narrow editor (content under 60 columns) shortens the layer hint and drops navigation.
fn help(narrow: bool, choices: &[String], field: &ConfigField) -> Vec<Hint> {
    let (choices, multiline) = (!choices.is_empty(), config_edit::is_multiline(field));
    let save = match (choices, multiline) {
        (true, _) => hints::SELECT,
        (false, true) => (key::CTRL_S, action::SAVE),
        _ => (key::ENTER, action::SAVE),
    };
    let layer = if narrow {
        action::LAYER
    } else {
        action::CHANGE_LAYER
    };
    let mut list = Vec::new();
    if choices && !narrow {
        list.push(hints::NAVIGATE);
    }
    list.extend([save, hints::CANCEL, (key::TAB, layer)]);
    list
}
